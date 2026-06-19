"""Deterministic glue for the ``trade-loop`` Claude Code skill.

The loop skill (``.claude/skills/trade-loop/SKILL.md``) is the endless,
ralph-style driver that turns the shared job queue into trade decisions: it
claims one pending job, runs the four-phase persona debate (the
``trade-orchestrate`` skill) in *fresh context*, writes the decision back, and
polls again forever. The *LLM* step lives in the skill prose; everything that
must stay deterministic and crash-safe lives here so it is importable and
unit-testable with a mocked orchestrator.

The load-bearing guarantees (mirroring plan ACs 6 and 7) are:

- **Crash recovery (AC6):** :func:`startup_reclaim` returns interrupted jobs
  from ``processing/`` to ``inbox/`` on launch so they are retried.
- **Exactly-once (AC6):** the store's :meth:`write_decision` refuses to
  overwrite an existing decision; :func:`run_one_job` swallows that
  ``FileExistsError`` so a re-run of an already-decided job is a no-op rather
  than a duplicate or a crash.
- **Never crash the forever-session (AC4/R2/R4):** any exception from the
  orchestrator is routed to :meth:`Store.fail`; the loop continues.
- **Fresh context per job (AC7):** :func:`run_one_job` is stateless between
  invocations — it holds no per-job state — so each job the skill runs in a
  sub-run starts clean and per-job latency does not grow with session length.

The actual orchestration (the LLM debate) is passed in as a callable so this
module never imports an LLM client and the loop logic is testable offline.
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.store import Store

__all__ = [
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "JobResult",
    "JobRoute",
    "startup_reclaim",
    "claim_next_job",
    "route_job",
    "run_one_job",
]

# Default idle poll interval when the inbox is empty. Configurable by the skill;
# kept here so the skill and any harness share one source of truth.
DEFAULT_POLL_INTERVAL_SECONDS: int = 30


@dataclass(frozen=True)
class JobResult:
    """Outcome of processing a single job.

    ``status`` is one of ``"done"`` (decision written), ``"failed"`` (routed to
    ``store.fail``), or ``"skipped"`` (a decision already existed — exactly-once
    no-op). ``error`` carries the failure text when ``status == "failed"``.
    """

    job_id: str
    status: str
    error: str | None = None


def startup_reclaim(store: Store) -> list[str]:
    """Return interrupted ``processing/`` jobs to the queue; return their ids.

    Called once when the loop session (re)starts. Anything still in the
    in-progress state was interrupted by a crash or kill mid-job; reclaiming it
    moves it back to pending so it is processed again. Combined with the
    exactly-once :meth:`Store.write_decision`, this gives crash-safe
    at-least-once processing with no duplicate output (AC6).
    """
    return store.reclaim_stale()


def claim_next_job(store: Store) -> dict[str, Any] | None:
    """Atomically claim one pending job, or ``None`` if the inbox is empty.

    Thin pass-through over :meth:`Store.claim` so the skill has a single import.
    The claim is atomic (``os.rename``); concurrent loops never double-claim.
    """
    return store.claim()


@dataclass(frozen=True)
class JobRoute:
    """How the loop should dispatch a claimed job, decided by its ``kind``.

    - ``kind == "single"``  -> ``action="orchestrate"``: run the LLM
      ``trade-orchestrate`` debate in fresh context (the existing path).
    - ``kind == "rebalance-apply"`` -> ``action="rebalance_apply"``: shell the
      deterministic, zero-LLM apply job; ``command`` is the argv to run
      (``python -m app.rebalance_apply <batch_id>``). NO LLM on this path.
    - ``kind == "screen"`` -> ``action="screen"``: run the LLM ``trade-screen``
      discovery step then the deterministic, atomic fan-out. Unlike a single,
      the screen job writes **no** ``decisions`` row and is NOT routed through
      :func:`run_one_job`'s ``write_decision``/``fail`` success path — it is
      marked ``done`` *inside* the fan-out transaction
      (:meth:`~app.sqlite_store.SqliteStore.enqueue_screened_batch`).
    """

    action: str
    job_id: str
    kind: str
    command: list[str] | None = None
    batch_id: str | None = None


def route_job(job: dict[str, Any]) -> JobRoute:
    """Classify a claimed ``job`` by its ``kind`` into a :class:`JobRoute`.

    This is the single source of truth for loop routing so the SKILL.md prose
    and any harness agree. ``kind`` defaults to ``"single"`` for back-compat
    with pre-rebalance jobs that carry no ``kind`` field.

    A ``rebalance-apply`` job is dispatched as a subprocess command — keeping it
    a separate ``python -m`` invocation is what guarantees it loads no LLM
    client (plan R1/AC7); the loop must NOT import or run it in-process via the
    orchestrate path.
    """
    job_id = job.get("id") or job.get("job_id") or "<unknown>"
    kind = job.get("kind") or "single"

    if kind == "rebalance-apply":
        batch_id = job.get("batch_id")
        command = [sys.executable, "-m", "app.rebalance_apply", str(batch_id)]
        return JobRoute(
            action="rebalance_apply",
            job_id=job_id,
            kind=kind,
            command=command,
            batch_id=batch_id,
        )

    if kind == "screen":
        # Discovery-only LLM step + deterministic atomic fan-out. The screen job
        # is marked done inside the fan-out txn (enqueue_screened_batch), so the
        # caller must NOT run this through write_decision/fail on success.
        return JobRoute(
            action="screen",
            job_id=job_id,
            kind=kind,
            batch_id=job.get("batch_id"),
        )

    return JobRoute(action="orchestrate", job_id=job_id, kind=kind)


def run_one_job(
    store: Store,
    job: dict[str, Any],
    orchestrate: Callable[[dict[str, Any]], dict[str, Any]],
) -> JobResult:
    """Process one claimed ``job`` end-to-end, never raising.

    ``orchestrate`` is the (LLM) callable that runs the four-phase debate for
    the job and returns the structured decision dict that
    :meth:`Store.write_decision` expects. In the live skill this is the
    ``trade-orchestrate`` sub-run; in tests it is a mock.

    Control flow, all exception-safe so the forever-loop survives any single
    bad job:

    - orchestrator raises -> :meth:`Store.fail` with the error, ``status="failed"``
    - decision already written for this ``job_id`` (re-run after a crash that
      happened *after* the write) -> swallow ``FileExistsError``,
      ``status="skipped"`` (exactly-once, AC6)
    - otherwise -> ``status="done"``

    Holds no state across calls, so each job runs in clean context (AC7).
    """
    job_id = job.get("id") or job.get("job_id")
    if not job_id:
        # Defensive: a claimed job with no id can't be persisted or failed by id.
        return JobResult(job_id="<unknown>", status="failed", error="job missing id")

    try:
        decision = orchestrate(job)
    except Exception as exc:  # noqa: BLE001 - the loop must never die on one job
        _safe_fail(store, job_id, f"{type(exc).__name__}: {exc}")
        return JobResult(job_id=job_id, status="failed", error=str(exc))

    try:
        store.write_decision(job_id, decision)
    except FileExistsError:
        # A decision already exists for this job_id. This is the genuine
        # mid-write-kill recovery case: write_decision wrote done/<id>.decision
        # .json first but was killed before clearing processing/<id>.json, so on
        # restart reclaim_stale put the job back and we re-ran it. The decision
        # stands (exactly-once, AC6) — but the stale processing marker must be
        # cleared here, otherwise the job is reclaimed and re-run as a perpetual
        # no-op on every subsequent restart.
        _clear_stale_marker(store, job_id)
        return JobResult(job_id=job_id, status="skipped")
    except Exception as exc:  # noqa: BLE001 - persistence failure must not kill loop
        _safe_fail(store, job_id, f"write_decision failed: {exc}")
        return JobResult(job_id=job_id, status="failed", error=str(exc))

    return JobResult(job_id=job_id, status="done")


def _safe_fail(store: Store, job_id: str, error: str) -> None:
    """Route a job to the failed state without letting fail() itself crash the loop."""
    # Last-resort guard: even fail() must not be able to kill the forever-loop.
    with contextlib.suppress(Exception):
        store.fail(job_id, error)


def _clear_stale_marker(store: Store, job_id: str) -> None:
    """Drop a leftover ``processing/<job_id>.json`` marker for an already-decided job.

    Used only on the exactly-once ``skipped`` path: the decision exists but a
    mid-write kill may have left the in-progress marker behind. Without this the
    job would be reclaimed and re-run as a no-op on every restart. Best-effort
    and never raises — the file-backed store exposes ``processing_dir``; other
    backends simply skip this (their claim/write state machine handles it).
    """
    processing_dir = getattr(store, "processing_dir", None)
    if processing_dir is None:
        return
    with contextlib.suppress(Exception):
        (processing_dir / f"{job_id}.json").unlink(missing_ok=True)
