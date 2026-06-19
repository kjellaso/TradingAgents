"""Shared job store between the no-LLM app and the Claude Code analysis loop.

The two halves of TradingAgents never call each other directly. They
communicate exclusively through a :class:`Store`: the app *enqueues* analysis
jobs and the long-running Claude Code session *claims* them, runs the persona
debate, and writes a structured decision back.

v1 is a **file-backed** implementation (:class:`FileStore`) — no database. A
job's status is encoded by *which directory* it lives in, and a job is claimed
by an atomic ``os.rename`` from ``inbox/`` to ``processing/``. On a single
filesystem ``rename`` is atomic, so exactly one caller can win a claim with no
locking and the design is crash-safe.

The :class:`Store` abstract base class fixes the public contract so a SQLite
(or other) backend can be dropped in later without touching callers.

Directory layout (default root ``~/.tradingagents/queue/``)::

    inbox/<job_id>.json               pending job
    processing/<job_id>.json          claimed / in progress
    done/<job_id>.json                finished marker
    done/<job_id>.decision.json       structured decision
    done/<job_id>.md                  human-readable decision
    failed/<job_id>.json              failed, with ``error`` field
    outcomes/<job_id>.json            realized-return outcome (written later)

For a ``single`` job, ``job_id`` is ``f"{trade_date}_{ticker}"`` so re-enqueue
is idempotent: the same ticker/date overwrites rather than duplicating. A
ticker-less ``rebalance-apply`` job is keyed ``f"{batch_id}_apply"`` instead.
"""

from __future__ import annotations

import glob
import json
import os
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

__all__ = ["Store", "FileStore", "make_job_id", "DEFAULT_ROOT"]

_DATE_FMT = "%Y-%m-%d"

DEFAULT_ROOT = Path.home() / ".tradingagents" / "queue"

# Subdirectories of the queue root. Job status == the directory the job lives in.
_INBOX = "inbox"
_PROCESSING = "processing"
_DONE = "done"
_FAILED = "failed"
_OUTCOMES = "outcomes"
_SUBDIRS = (_INBOX, _PROCESSING, _DONE, _FAILED, _OUTCOMES)


def make_job_id(
    ticker: str | None = None,
    trade_date: str | None = None,
    *,
    kind: str = "single",
    batch_id: str | None = None,
) -> str:
    """Return the canonical, idempotent job id for a job.

    - ``single`` jobs are keyed ``f"{trade_date}_{ticker}"`` so re-enqueueing
      the same ticker/date overwrites rather than duplicating.
    - ``rebalance-apply`` jobs are ticker-less and keyed ``f"{batch_id}_apply"``
      so the single apply step for a batch is idempotent.
    - ``screen`` jobs are ticker-less and keyed ``f"{batch_id}_screen"`` so the
      one discovery step for a batch is idempotent (the deterministic id is the
      authoritative double-click guard).
    """
    if kind == "rebalance-apply":
        if not batch_id:
            raise ValueError("rebalance-apply job requires a 'batch_id'")
        return f"{batch_id}_apply"
    if kind == "screen":
        if not batch_id:
            raise ValueError("screen job requires a 'batch_id'")
        return f"{batch_id}_screen"
    if not ticker or not trade_date:
        raise ValueError("single job requires non-empty 'ticker' and 'trade_date'")
    return f"{trade_date}_{ticker}"


def _utcnow_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _parse_date(value: Any) -> date | None:
    """Parse a ``YYYY-MM-DD`` string into a ``date``, or ``None`` if invalid."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, _DATE_FMT).date()
    except ValueError:
        return None


class Store(ABC):
    """Abstract job-store contract shared by both halves of the system.

    A v1 file-backed implementation lives in :class:`FileStore`. The interface
    is deliberately small and backend-agnostic so a SQLite implementation can
    be dropped in behind it later without changing any caller.
    """

    @abstractmethod
    def enqueue(self, job: dict[str, Any]) -> str:
        """Enqueue an analysis ``job`` as pending and return its ``job_id``.

        ``job`` must contain at least a ``trade_date`` and a ``kind`` (defaults
        to ``"single"`` when absent). For ``kind == "single"`` a ``ticker`` is
        also required; for other kinds (e.g. ``"rebalance-apply"``) the ticker
        is optional and a ``batch_id`` keys the job instead. Missing bookkeeping
        fields (``id``, ``created_at``) are filled in. Enqueueing a job whose
        ``job_id`` already exists is idempotent (it overwrites).
        """

    @abstractmethod
    def claim(self) -> dict[str, Any] | None:
        """Atomically claim one pending job, or return ``None`` if none exist.

        Claiming moves the job from pending to in-progress. The move is atomic:
        if two callers race for the same job, exactly one succeeds and the other
        moves on. The returned dict is the claimed job's payload.
        """

    @abstractmethod
    def write_decision(self, job_id: str, decision: dict[str, Any]) -> None:
        """Record the structured ``decision`` for ``job_id`` and mark it done.

        Writes the structured decision plus a human-readable rendering and moves
        the job to the done state. This is **exactly-once**: a second call for an
        already-decided ``job_id`` raises rather than producing a duplicate.
        """

    @abstractmethod
    def fail(self, job_id: str, error: str) -> None:
        """Mark ``job_id`` as failed, recording ``error``."""

    @abstractmethod
    def write_outcome(self, job_id: str, outcome: dict[str, Any]) -> None:
        """Record a realized-return ``outcome`` for a previously-decided job."""

    @abstractmethod
    def reclaim_stale(self) -> list[str]:
        """Recover jobs stuck in-progress from a crash; return their ids.

        Anything left in the in-progress state when the loop (re)starts was
        interrupted mid-run. Reclaiming returns it to pending so it is picked up
        and completed again. Combined with exactly-once :meth:`write_decision`,
        this gives crash-safe at-least-once processing with no duplicate output.
        """

    # -- read / query API ----------------------------------------------------
    #
    # These let consumers (scheduler, triggers, outcomes, dashboard/api) read
    # the store through the interface instead of reaching into a backend's
    # private directory layout / filename scheme. Both FileStore and a future
    # SqliteStore implement them, so callers are backend-agnostic.

    @abstractmethod
    def list_decisions(self) -> list[dict[str, Any]]:
        """Return every written decision record (newest first is not required).

        Each record carries at least ``job_id``, ``kind``, ``ticker``,
        ``trade_date``, ``rating``, and ``price_target``.
        """

    @abstractmethod
    def get_decision(self, job_id: str) -> dict[str, Any] | None:
        """Return the decision record for ``job_id``, or ``None`` if absent."""

    @abstractmethod
    def latest_decision(self, ticker: str) -> dict[str, Any] | None:
        """Return the most recent decision record for ``ticker``, or ``None``.

        "Most recent" is by ``trade_date``. Only ``single`` decisions for the
        ticker are considered.
        """

    @abstractmethod
    def latest_decision_date(self, ticker: str) -> date | None:
        """Return the ``trade_date`` of ``ticker``'s newest decision, or ``None``.

        A thin, parse-free helper for the scheduler's cadence/due query so it
        never has to crack open a filename or record itself.
        """

    @abstractmethod
    def iter_undecided_outcomes(self) -> Iterator[tuple[str, dict[str, Any]]]:
        """Yield ``(job_id, decision)`` for decided jobs without an outcome yet.

        ``rebalance-apply`` decisions are excluded — they carry no ticker return
        to resolve. The outcome tracker iterates this to resolve matured trades
        exactly once.
        """

    @abstractmethod
    def list_outcomes(self) -> list[dict[str, Any]]:
        """Return every recorded realized-return outcome record."""

    @abstractmethod
    def queue_counts(self) -> dict[str, int]:
        """Return a mapping of queue state -> job count.

        Keys: ``inbox``, ``processing``, ``done``, ``failed``.
        """

    @abstractmethod
    def has_open_job(self, ticker: str, trade_date: str) -> bool:
        """Return whether a pending/in-progress job exists for ticker/date.

        Used by the scheduler/triggers to avoid double-enqueueing a ticker that
        is already queued for the same trade date.
        """


class FileStore(Store):
    """File-backed v1 :class:`Store`. No database, no locking.

    All state is JSON files on disk under ``root``; status is the directory.
    Claims use an atomic ``os.rename`` so concurrent loops never double-claim.
    """

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        """Create the store under ``root`` (default :data:`DEFAULT_ROOT`).

        All required subdirectories are created eagerly so callers never have to
        check for their existence.
        """
        self.root = Path(root) if root is not None else DEFAULT_ROOT
        for name in _SUBDIRS:
            (self.root / name).mkdir(parents=True, exist_ok=True)

    # -- directory accessors -------------------------------------------------

    @property
    def inbox_dir(self) -> Path:
        return self.root / _INBOX

    @property
    def processing_dir(self) -> Path:
        return self.root / _PROCESSING

    @property
    def done_dir(self) -> Path:
        return self.root / _DONE

    @property
    def failed_dir(self) -> Path:
        return self.root / _FAILED

    @property
    def outcomes_dir(self) -> Path:
        return self.root / _OUTCOMES

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        with path.open(encoding="utf-8") as fh:
            return json.load(fh)

    def _claimed_job_or_stub(self, processing_path: Path, job_id: str) -> dict[str, Any]:
        """Return the claimed job payload, or a minimal stub if it's gone."""
        if processing_path.exists():
            return self._read_json(processing_path)
        return {"id": job_id}

    @staticmethod
    def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
        """Write ``payload`` to ``path`` atomically via a temp file + rename.

        A reader never observes a half-written file: data lands in a sibling
        temp file that is then atomically renamed over the target.
        """
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    # -- Store interface -----------------------------------------------------

    def enqueue(self, job: dict[str, Any]) -> str:
        kind = job.get("kind") or "single"
        trade_date = job.get("trade_date")
        ticker = job.get("ticker")
        batch_id = job.get("batch_id")
        if not trade_date:
            raise ValueError("job must include a non-empty 'trade_date'")
        if kind == "single" and not ticker:
            raise ValueError("a 'single' job must include a non-empty 'ticker'")

        job_id = make_job_id(ticker, trade_date, kind=kind, batch_id=batch_id)
        record = {
            "id": job_id,
            "kind": kind,
            "ticker": ticker,
            "trade_date": trade_date,
            "batch_id": batch_id,
            "asset_type": job.get("asset_type"),
            "priority": job.get("priority", 0),
            "reason": job.get("reason"),
            "created_at": job.get("created_at") or _utcnow_iso(),
        }
        # Idempotent: same job_id overwrites in place rather than duplicating.
        self._atomic_write_json(self.inbox_dir / f"{job_id}.json", record)
        return job_id

    def claim(self) -> dict[str, Any] | None:
        # Higher priority first, then oldest job_id for stable FIFO-ish order.
        candidates = sorted(
            self.inbox_dir.glob("*.json"),
            key=lambda p: (-self._priority_of(p), p.name),
        )
        for src in candidates:
            dst = self.processing_dir / src.name
            try:
                os.rename(src, dst)
            except (FileNotFoundError, OSError):
                # Another claimer won the race for this file; try the next one.
                continue
            return self._read_json(dst)
        return None

    def _priority_of(self, path: Path) -> int:
        try:
            return int(self._read_json(path).get("priority", 0) or 0)
        except (OSError, ValueError, json.JSONDecodeError):
            return 0

    def write_decision(self, job_id: str, decision: dict[str, Any]) -> None:
        decision_path = self.done_dir / f"{job_id}.decision.json"
        # Exactly-once: refuse to overwrite an existing decision for this job.
        if decision_path.exists():
            raise FileExistsError(f"decision already written for job_id={job_id!r}")

        # Tolerate a missing claimed marker (e.g. reclaimed) but keep context.
        processing_path = self.processing_dir / f"{job_id}.json"
        job = self._claimed_job_or_stub(processing_path, job_id)

        ticker = decision.get("ticker") or job.get("ticker")
        trade_date = decision.get("trade_date") or job.get("trade_date")
        kind = decision.get("kind") or job.get("kind") or "single"
        record = {
            "job_id": job_id,
            "kind": kind,
            "ticker": ticker,
            "trade_date": trade_date,
            "rating": decision.get("rating"),
            "executive_summary": decision.get("executive_summary"),
            "investment_thesis": decision.get("investment_thesis"),
            "price_target": decision.get("price_target"),
            "time_horizon": decision.get("time_horizon"),
            "raw": decision.get("raw", decision),
        }
        # Write decision + human-readable rendering before clearing the marker.
        self._atomic_write_json(decision_path, record)
        self._write_decision_markdown(job_id, record)

        marker = self.done_dir / f"{job_id}.json"
        self._atomic_write_json(
            marker, {**job, "id": job_id, "done_at": _utcnow_iso()}
        )
        # Move processing -> done by clearing the claimed marker.
        processing_path.unlink(missing_ok=True)

    def _write_decision_markdown(self, job_id: str, record: dict[str, Any]) -> None:
        def field(label: str, key: str) -> str:
            value = record.get(key)
            return f"**{label}:** {value}\n\n" if value not in (None, "") else ""

        lines = [
            f"# Trade decision — {record.get('ticker') or job_id}\n",
            f"*Job:* `{job_id}`  *Trade date:* {record.get('trade_date') or 'n/a'}\n",
            "\n",
            field("Rating", "rating"),
            field("Price target", "price_target"),
            field("Time horizon", "time_horizon"),
        ]
        summary = record.get("executive_summary")
        if summary:
            lines.append(f"## Executive summary\n\n{summary}\n\n")
        thesis = record.get("investment_thesis")
        if thesis:
            lines.append(f"## Investment thesis\n\n{thesis}\n")
        (self.done_dir / f"{job_id}.md").write_text("".join(lines), encoding="utf-8")

    def fail(self, job_id: str, error: str) -> None:
        processing_path = self.processing_dir / f"{job_id}.json"
        job = self._claimed_job_or_stub(processing_path, job_id)
        record = {**job, "id": job_id, "error": error, "failed_at": _utcnow_iso()}
        self._atomic_write_json(self.failed_dir / f"{job_id}.json", record)
        processing_path.unlink(missing_ok=True)

    def write_outcome(self, job_id: str, outcome: dict[str, Any]) -> None:
        record = {"job_id": job_id, **outcome}
        record.setdefault("resolved_at", _utcnow_iso())
        self._atomic_write_json(self.outcomes_dir / f"{job_id}.json", record)

    def reclaim_stale(self) -> list[str]:
        reclaimed: list[str] = []
        for src in sorted(self.processing_dir.glob("*.json")):
            dst = self.inbox_dir / src.name
            try:
                os.rename(src, dst)
            except (FileNotFoundError, OSError):
                continue
            reclaimed.append(src.stem)
        return reclaimed

    # -- read / query API ----------------------------------------------------

    def _safe_read_json(self, path: Path) -> dict[str, Any] | None:
        """Read JSON tolerantly, returning ``None`` on any read/parse error."""
        try:
            return self._read_json(path)
        except (OSError, json.JSONDecodeError):
            return None

    def list_decisions(self) -> list[dict[str, Any]]:
        decisions: list[dict[str, Any]] = []
        for path in sorted(self.done_dir.glob("*.decision.json")):
            rec = self._safe_read_json(path)
            if rec is None:
                continue
            rec.setdefault("job_id", path.name[: -len(".decision.json")])
            rec.setdefault("kind", "single")
            decisions.append(rec)
        return decisions

    def get_decision(self, job_id: str) -> dict[str, Any] | None:
        rec = self._safe_read_json(self.done_dir / f"{job_id}.decision.json")
        if rec is None:
            return None
        rec.setdefault("job_id", job_id)
        rec.setdefault("kind", "single")
        return rec

    def latest_decision(self, ticker: str) -> dict[str, Any] | None:
        latest_date, latest_rec = self._latest_single_decision(ticker)
        return latest_rec if latest_date is not None else None

    def latest_decision_date(self, ticker: str) -> date | None:
        latest_date, _ = self._latest_single_decision(ticker)
        return latest_date

    def _latest_single_decision(
        self, ticker: str
    ) -> tuple[date | None, dict[str, Any] | None]:
        """Return ``(trade_date, record)`` for the newest single decision of a ticker."""
        latest_date: date | None = None
        latest_rec: dict[str, Any] | None = None
        # The glob is only a non-authoritative pre-filter (and must escape any
        # glob metacharacters in the ticker so a literal like ``BRK.B`` matches);
        # the in-record ``ticker`` equality check below is the load-bearing guard
        # that rejects substring collisions (e.g. ``C`` vs ``BRK_C``).
        for path in self.done_dir.glob(f"*_{glob.escape(ticker)}.decision.json"):
            rec = self._safe_read_json(path)
            if rec is None or (rec.get("kind") or "single") != "single":
                continue
            if rec.get("ticker") != ticker:
                continue
            d = _parse_date(rec.get("trade_date"))
            if d is None:
                continue
            if latest_date is None or d > latest_date:
                latest_date, latest_rec = d, rec
        return latest_date, latest_rec

    def iter_undecided_outcomes(self) -> Iterator[tuple[str, dict[str, Any]]]:
        for path in sorted(self.done_dir.glob("*.decision.json")):
            job_id = path.name[: -len(".decision.json")]
            if (self.outcomes_dir / f"{job_id}.json").exists():
                continue
            rec = self._safe_read_json(path)
            if rec is None:
                continue
            # rebalance-apply decisions carry no ticker return to resolve.
            if (rec.get("kind") or "single") == "rebalance-apply":
                continue
            yield job_id, rec

    def list_outcomes(self) -> list[dict[str, Any]]:
        outcomes: list[dict[str, Any]] = []
        for path in sorted(self.outcomes_dir.glob("*.json")):
            rec = self._safe_read_json(path)
            if rec is None:
                continue
            rec.setdefault("job_id", path.stem)
            outcomes.append(rec)
        return outcomes

    def queue_counts(self) -> dict[str, int]:
        return {
            "inbox": len(list(self.inbox_dir.glob("*.json"))),
            "processing": len(list(self.processing_dir.glob("*.json"))),
            # done/ holds both the marker and the .decision.json; count markers.
            "done": len(
                [
                    p
                    for p in self.done_dir.glob("*.json")
                    if not p.name.endswith(".decision.json")
                ]
            ),
            "failed": len(list(self.failed_dir.glob("*.json"))),
        }

    def has_open_job(self, ticker: str, trade_date: str) -> bool:
        # Keep the single-job id scheme in one place (make_job_id) so this never
        # diverges from how the job was actually keyed on enqueue.
        name = f"{make_job_id(ticker, trade_date)}.json"
        return (self.inbox_dir / name).exists() or (self.processing_dir / name).exists()
