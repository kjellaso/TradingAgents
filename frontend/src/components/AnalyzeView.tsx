import { createSignal, onCleanup, onMount, For, Show, JSX } from "solid-js";
import {
  apiPostAnalyze,
  apiGetQueue,
  apiGetStrategies,
  type QueueCounts,
  type AnalyzeResponse,
} from "../lib/api";

const POLL_INTERVAL_MS = 3000;
const POLL_TIMEOUT_MS = 30000;

type AnalyzeState =
  | { phase: "idle" }
  | { phase: "loading" }
  | { phase: "queued"; result: AnalyzeResponse; queue: QueueCounts | null }
  | { phase: "error"; message: string };

export function AnalyzeView(): JSX.Element {
  const [state, setState] = createSignal<AnalyzeState>({ phase: "idle" });

  // Strategy selection — fetched from the API so the list/default stay in sync
  // with the backend (app/strategy.py).
  const [strategies, setStrategies] = createSignal<string[]>([]);
  const [strategy, setStrategy] = createSignal<string>("");

  onMount(async () => {
    try {
      const s = await apiGetStrategies();
      setStrategies(s.strategies);
      setStrategy(s.default);
    } catch {
      // Backend not reachable yet — leave the selector empty; Analyze still
      // works (backend applies its own default).
    }
  });

  // Queue polling
  let pollTimer: ReturnType<typeof setInterval> | null = null;
  let pollStart = 0;

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  onCleanup(stopPolling);

  function startPolling() {
    pollStart = Date.now();
    stopPolling();
    pollTimer = setInterval(async () => {
      if (Date.now() - pollStart > POLL_TIMEOUT_MS) {
        stopPolling();
        return;
      }
      try {
        const q = await apiGetQueue();
        const counts = q.queue;
        setState((prev) => {
          if (prev.phase !== "queued") return prev;
          return { ...prev, queue: counts };
        });
        // Stop polling when all jobs resolved
        const total = counts.inbox + counts.processing + counts.done + counts.failed;
        if (total > 0 && counts.done + counts.failed >= total) {
          stopPolling();
        }
      } catch {
        // Non-fatal — keep polling
      }
    }, POLL_INTERVAL_MS);
  }

  async function handleAnalyze() {
    setState({ phase: "loading" });
    stopPolling();
    try {
      const result = await apiPostAnalyze(strategy() || undefined);
      setState({ phase: "queued", result, queue: null });
      startPolling();
    } catch (err) {
      setState({
        phase: "error",
        message: err instanceof Error ? err.message : "Unknown error",
      });
    }
  }

  function handleReset() {
    stopPolling();
    setState({ phase: "idle" });
  }

  const isLoading = () => state().phase === "loading";

  return (
    <div class="page-enter flex flex-col items-center justify-center min-h-[60vh] gap-8">
      {/* ── Title ────────────────────────────────────────────────────── */}
      <div class="text-center space-y-2">
        <h1 class="font-display font-bold text-2xl tracking-widest text-base-content/80 uppercase">
          Portfolio Analysis
        </h1>
        <p class="text-base-content/40 font-mono text-sm max-w-md">
          Queues a rebalance analysis across your universe. The interactive
          trade-loop session will pick it up and run the per-ticker debates.
        </p>
      </div>

      {/* ── Strategy selector ────────────────────────────────────────── */}
      <Show when={strategies().length > 0}>
        <label class="form-control w-full max-w-xs">
          <span class="label-text font-mono text-xs text-base-content/50 uppercase tracking-wider mb-1">
            Strategy
          </span>
          <select
            class="select select-bordered select-sm font-mono"
            value={strategy()}
            onChange={(e) => setStrategy(e.currentTarget.value)}
            data-testid="strategy-select"
            disabled={isLoading()}
          >
            <For each={strategies()}>{(s) => <option value={s}>{s}</option>}</For>
          </select>
        </label>
      </Show>

      {/* ── Main Analyze button (always visible) ─────────────────────── */}
      <button
        class="analyze-btn btn btn-success btn-lg px-12 font-display font-bold text-xl tracking-wider uppercase"
        disabled={isLoading()}
        onClick={handleAnalyze}
        data-testid="analyze-button"
        aria-label="Analyze portfolio"
      >
        <Show when={isLoading()} fallback="Analyze">
          <span class="loading loading-spinner loading-sm mr-2" />
          Queuing…
        </Show>
      </button>

      {/* ── State feedback ───────────────────────────────────────────── */}
      <Show when={state().phase === "error"}>
        <div class="alert alert-error max-w-lg" role="alert">
          <svg
            xmlns="http://www.w3.org/2000/svg"
            class="w-5 h-5 shrink-0"
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
          >
            <path
              stroke-linecap="round"
              stroke-linejoin="round"
              stroke-width="2"
              d="M6 18L18 6M6 6l12 12"
            />
          </svg>
          <div>
            <div class="font-bold">Analysis failed</div>
            <div class="text-xs font-mono">
              {(state() as { phase: "error"; message: string }).message}
            </div>
          </div>
          <button class="btn btn-xs btn-ghost ml-auto" onClick={handleReset}>
            Retry
          </button>
        </div>
      </Show>

      <Show when={state().phase === "queued"}>
        <QueuedPanel
          result={(state() as { phase: "queued"; result: AnalyzeResponse; queue: QueueCounts | null }).result}
          queue={(state() as { phase: "queued"; result: AnalyzeResponse; queue: QueueCounts | null }).queue}
          onReset={handleReset}
        />
      </Show>

      {/* ── Paper label ──────────────────────────────────────────────── */}
      <div class="badge badge-warning badge-lg gap-2 font-mono" data-testid="paper-label">
        <span class="w-2 h-2 rounded-full bg-warning-content pulse-dot" />
        Paper portfolio — no real orders
      </div>
    </div>
  );
}

function QueuedPanel(props: {
  result: AnalyzeResponse;
  queue: QueueCounts | null;
  onReset: () => void;
}): JSX.Element {
  return (
    <div class="card bg-base-200 border border-success/30 shadow-xl w-full max-w-lg stat-grid-bg">
      <div class="card-body gap-4">
        {/* Success header */}
        <div class="flex items-center gap-2">
          <span class="w-2.5 h-2.5 rounded-full bg-success pulse-dot" />
          <span class="text-success font-display font-bold tracking-wide">
            Analysis queued — processing in background
          </span>
        </div>

        {/* Batch info */}
        <div class="bg-base-300/50 rounded-lg p-3 space-y-1 font-mono text-sm">
          <div class="flex justify-between">
            <span class="text-base-content/50">batch_id</span>
            <span
              class="text-success text-xs break-all"
              data-testid="batch-id"
            >
              {props.result.batch_id}
            </span>
          </div>
          <div class="flex justify-between">
            <span class="text-base-content/50">universe</span>
            <span class="text-base-content/80">
              {props.result.n_universe} ticker
              {props.result.n_universe !== 1 ? "s" : ""}
            </span>
          </div>
          <div class="flex justify-between">
            <span class="text-base-content/50">status</span>
            <span class="text-success">{props.result.status}</span>
          </div>
          <div class="flex justify-between">
            <span class="text-base-content/50">strategy</span>
            <span class="text-base-content/80" data-testid="queued-strategy">
              {props.result.strategy}
            </span>
          </div>
        </div>

        {/* Queue status */}
        <Show when={props.queue}>
          {(q) => <QueueStatus counts={q()} />}
        </Show>
        <Show when={props.queue === null}>
          <div class="flex items-center gap-2 text-base-content/40 font-mono text-xs">
            <span class="loading loading-dots loading-xs" />
            Fetching queue status…
          </div>
        </Show>

        <button
          class="btn btn-xs btn-ghost font-mono opacity-50 hover:opacity-100 self-end"
          onClick={() => props.onReset()}
        >
          ← New analysis
        </button>
      </div>
    </div>
  );
}

function QueueStatus(props: { counts: QueueCounts }): JSX.Element {
  const total = () =>
    props.counts.inbox +
    props.counts.processing +
    props.counts.done +
    props.counts.failed;
  const done = () => props.counts.done + props.counts.failed;
  const pct = () => (total() > 0 ? Math.round((done() / total()) * 100) : 0);

  return (
    <div class="space-y-2" data-testid="queue-status">
      {/* Progress bar */}
      <div class="w-full bg-base-300 rounded-full h-1.5">
        <div
          class="bg-success h-1.5 rounded-full transition-all duration-500"
          style={{ width: `${pct()}%` }}
        />
      </div>

      {/* Counts */}
      <div class="grid grid-cols-4 gap-1 font-mono text-xs text-center">
        <div>
          <div class="text-base-content/40">inbox</div>
          <div class="text-base-content/70">{props.counts.inbox}</div>
        </div>
        <div>
          <div class="text-base-content/40">processing</div>
          <div class="text-warning">{props.counts.processing}</div>
        </div>
        <div>
          <div class="text-base-content/40">done</div>
          <div class="value-up">{props.counts.done}</div>
        </div>
        <div>
          <div class="text-base-content/40">failed</div>
          <div class={props.counts.failed > 0 ? "value-down" : "text-base-content/30"}>
            {props.counts.failed}
          </div>
        </div>
      </div>
    </div>
  );
}
