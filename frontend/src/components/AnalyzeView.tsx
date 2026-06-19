import { createSignal, createResource, onCleanup, onMount, For, Show, JSX } from "solid-js";
import {
  apiPostAnalyze,
  apiGetQueue,
  apiGetStrategies,
  apiGetUniverse,
  apiPutUniverse,
  apiGetScreen,
  type QueueCounts,
  type AnalyzeResponse,
  type UniverseResponse,
  type ScreenResponse,
} from "../lib/api";

const POLL_INTERVAL_MS = 3000;
const POLL_TIMEOUT_MS = 30000;

type AnalyzeState =
  | { phase: "idle" }
  | { phase: "loading" }
  | { phase: "queued"; result: AnalyzeResponse; queue: QueueCounts | null; screen: ScreenResponse | null }
  | { phase: "error"; message: string };

type SaveState =
  | { kind: "idle" }
  | { kind: "saving" }
  | { kind: "saved" }
  | { kind: "invalid"; message: string };

export function AnalyzeView(): JSX.Element {
  const [state, setState] = createSignal<AnalyzeState>({ phase: "idle" });

  // Strategy selection — fetched from the API so the list/default stay in sync
  // with the backend (app/strategy.py).
  const [strategies, setStrategies] = createSignal<string[]>([]);
  const [strategy, setStrategy] = createSignal<string>("");

  // Universe selection state (controlled locally, initialised from createResource)
  const [selectedThemes, setSelectedThemes] = createSignal<string[]>([]);
  const [selectedExchanges, setSelectedExchanges] = createSignal<string[]>([]);
  const [cap, setCap] = createSignal<number>(10);
  const [saveState, setSaveState] = createSignal<SaveState>({ kind: "idle" });
  const [universeSeeded, setUniverseSeeded] = createSignal(false);

  // Load persisted universe selection + option lists from the API.
  const [universe] = createResource(apiGetUniverse);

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

  // ── Universe helpers ───────────────────────────────────────────────────────

  function toggleTheme(theme: string) {
    setSelectedThemes((prev) =>
      prev.includes(theme) ? prev.filter((t) => t !== theme) : [...prev, theme],
    );
  }

  function toggleExchange(code: string) {
    setSelectedExchanges((prev) =>
      prev.includes(code) ? prev.filter((e) => e !== code) : [...prev, code],
    );
  }

  async function handleSave() {
    setSaveState({ kind: "saving" });
    try {
      await apiPutUniverse({
        themes: selectedThemes(),
        exchanges: selectedExchanges(),
        cap: cap(),
      });
      setSaveState({ kind: "saved" });
      setTimeout(() => setSaveState({ kind: "idle" }), 2000);
    } catch (err) {
      // Try to extract a 422 detail message from the thrown error.
      const e = err as { detail?: string; message?: string };
      let msg = "Validation failed";
      if (e.detail) {
        try {
          const parsed = JSON.parse(e.detail) as { detail?: string };
          msg = parsed.detail ?? e.detail;
        } catch {
          msg = e.detail;
        }
      } else if (e.message) {
        msg = e.message;
      }
      setSaveState({ kind: "invalid", message: msg });
    }
  }

  // ── Queue + screen polling ─────────────────────────────────────────────────

  let pollTimer: ReturnType<typeof setInterval> | null = null;
  let pollStart = 0;

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  onCleanup(stopPolling);

  function startPolling(batchId: string | null) {
    pollStart = Date.now();
    stopPolling();
    pollTimer = setInterval(async () => {
      if (Date.now() - pollStart > POLL_TIMEOUT_MS) {
        stopPolling();
        return;
      }
      try {
        const [qRes, screenRes] = await Promise.all([
          apiGetQueue(),
          batchId ? apiGetScreen(batchId).catch(() => null) : Promise.resolve(null),
        ]);
        const counts = qRes.queue;
        setState((prev) => {
          if (prev.phase !== "queued") return prev;
          return { ...prev, queue: counts, screen: screenRes };
        });
        // Stop queue polling when all jobs resolved.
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
      // Detect screen mode: the response has a `mode` field set to 'screen'.
      const screenBatchId = result.mode === "screen" ? result.batch_id : null;
      setState({ phase: "queued", result, queue: null, screen: null });
      startPolling(screenBatchId);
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

      {/* ── Universe selection panel ──────────────────────────────────── */}
      <Show
        when={!universe.loading}
        fallback={
          <div class="flex justify-center py-4">
            <span class="loading loading-bars loading-sm text-success" />
          </div>
        }
      >
        <Show when={universe() !== undefined && !universe.error}>
          <UniversePanel
            universe={universe()!}
            selectedThemes={selectedThemes()}
            selectedExchanges={selectedExchanges()}
            cap={cap()}
            saveState={saveState()}
            disabled={isLoading()}
            seeded={universeSeeded()}
            onSeed={() => {
              if (!universeSeeded() && universe()) {
                const u = universe()!;
                setSelectedThemes(u.themes);
                setSelectedExchanges(u.exchanges);
                setCap(u.cap);
                setUniverseSeeded(true);
              }
            }}
            onToggleTheme={toggleTheme}
            onToggleExchange={toggleExchange}
            onCapChange={setCap}
            onSave={handleSave}
          />
        </Show>
        <Show when={universe.error}>
          <div class="text-base-content/30 font-mono text-xs">
            Universe config unavailable — using legacy mode
          </div>
        </Show>
      </Show>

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
          result={(state() as { phase: "queued"; result: AnalyzeResponse; queue: QueueCounts | null; screen: ScreenResponse | null }).result}
          queue={(state() as { phase: "queued"; result: AnalyzeResponse; queue: QueueCounts | null; screen: ScreenResponse | null }).queue}
          screen={(state() as { phase: "queued"; result: AnalyzeResponse; queue: QueueCounts | null; screen: ScreenResponse | null }).screen}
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

// ── Universe selection panel ───────────────────────────────────────────────

function UniversePanel(props: {
  universe: UniverseResponse;
  selectedThemes: string[];
  selectedExchanges: string[];
  cap: number;
  saveState: SaveState;
  disabled: boolean;
  seeded: boolean;
  onSeed: () => void;
  onToggleTheme: (theme: string) => void;
  onToggleExchange: (code: string) => void;
  onCapChange: (cap: number) => void;
  onSave: () => void;
}): JSX.Element {
  // Seed local signals from the loaded universe on first render.
  // Use onMount so it runs inside SolidJS's reactive scheduler, not at
  // component-function call time (avoids solid/reactivity warnings).
  onMount(() => {
    if (!props.seeded) {
      props.onSeed();
    }
  });

  const isSaving = () => props.saveState.kind === "saving";

  return (
    <div class="card bg-base-200 border border-base-300 shadow-xl stat-grid-bg w-full max-w-lg">
      <div class="card-body gap-4">
        <h2 class="font-display font-bold text-sm tracking-widest text-base-content/60 uppercase">
          Universe Selection
        </h2>

        {/* ── Theme toggles ── */}
        <div class="space-y-1.5">
          <span class="font-mono text-xs text-base-content/50 uppercase tracking-wider">
            Themes
          </span>
          <div class="flex flex-wrap gap-2">
            <For each={props.universe.available_themes}>
              {(theme) => {
                const active = () => props.selectedThemes.includes(theme);
                return (
                  <button
                    class={`btn btn-xs font-mono tracking-wide capitalize transition-all ${
                      active()
                        ? "btn-success"
                        : "btn-ghost border border-base-300 text-base-content/40 hover:text-base-content/70"
                    }`}
                    disabled={props.disabled || isSaving()}
                    onClick={() => props.onToggleTheme(theme)}
                    data-testid="theme-toggle"
                    data-theme={theme}
                    aria-pressed={active()}
                  >
                    {theme}
                  </button>
                );
              }}
            </For>
          </div>
        </div>

        {/* ── Exchange multi-select ── */}
        <div class="space-y-1.5">
          <span class="font-mono text-xs text-base-content/50 uppercase tracking-wider">
            Exchanges
          </span>
          <div class="flex flex-wrap gap-2">
            <For each={props.universe.available_exchanges}>
              {(ex) => {
                const active = () => props.selectedExchanges.includes(ex.code);
                return (
                  <button
                    class={`btn btn-xs font-mono tracking-wide transition-all ${
                      active()
                        ? "btn-info"
                        : "btn-ghost border border-base-300 text-base-content/40 hover:text-base-content/70"
                    }`}
                    disabled={props.disabled || isSaving()}
                    onClick={() => props.onToggleExchange(ex.code)}
                    data-testid="exchange-select"
                    data-exchange={ex.code}
                    aria-pressed={active()}
                    title={ex.display}
                  >
                    {ex.code}
                  </button>
                );
              }}
            </For>
          </div>
        </div>

        {/* ── Cap input ── */}
        <div class="space-y-1.5">
          <label
            class="font-mono text-xs text-base-content/50 uppercase tracking-wider"
            for="cap-input"
          >
            Universe cap
          </label>
          <div class="flex items-center gap-3">
            <input
              id="cap-input"
              type="number"
              min="1"
              max="50"
              class="input input-bordered input-sm font-mono w-24"
              value={props.cap}
              onInput={(e) => {
                const v = parseInt(e.currentTarget.value, 10);
                if (!isNaN(v)) props.onCapChange(Math.min(50, Math.max(1, v)));
              }}
              disabled={props.disabled || isSaving()}
              data-testid="cap-input"
              aria-label="Universe cap (1–50)"
            />
            <span class="font-mono text-xs text-base-content/30">max tickers per run (1–50)</span>
          </div>
        </div>

        {/* ── Save button + feedback ── */}
        <div class="flex items-center gap-3 pt-1">
          <button
            class="btn btn-sm btn-outline font-mono"
            disabled={props.disabled || isSaving()}
            onClick={() => props.onSave()}
            data-testid="universe-save"
            aria-label="Save universe selection"
          >
            <Show when={isSaving()} fallback="Save selection">
              <span class="loading loading-spinner loading-xs mr-1" />
              Saving…
            </Show>
          </button>

          <Show when={props.saveState.kind === "saved"}>
            <span class="text-success font-mono text-xs">Saved</span>
          </Show>
          <Show when={props.saveState.kind === "invalid"}>
            <span class="text-error font-mono text-xs">
              {(props.saveState as { kind: "invalid"; message: string }).message}
            </span>
          </Show>
        </div>
      </div>
    </div>
  );
}

// ── Queued panel ───────────────────────────────────────────────────────────

function QueuedPanel(props: {
  result: AnalyzeResponse;
  queue: QueueCounts | null;
  screen: ScreenResponse | null;
  onReset: () => void;
}): JSX.Element {
  const isScreenMode = () => props.result.mode === "screen";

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
          <Show when={!isScreenMode()}>
            <div class="flex justify-between">
              <span class="text-base-content/50">universe</span>
              <span class="text-base-content/80">
                {props.result.n_universe} ticker
                {props.result.n_universe !== 1 ? "s" : ""}
              </span>
            </div>
          </Show>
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
          <Show when={isScreenMode()}>
            <div class="flex justify-between">
              <span class="text-base-content/50">mode</span>
              <span class="text-info font-bold">screen</span>
            </div>
          </Show>
        </div>

        {/* Screen status (screen mode only) */}
        <Show when={isScreenMode()}>
          <ScreenStatusPanel screen={props.screen} />
        </Show>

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

// ── Screen status panel ────────────────────────────────────────────────────

function ScreenStatusPanel(props: { screen: ScreenResponse | null }): JSX.Element {
  const s = () => props.screen;
  const status = () => s()?.status;

  return (
    <div
      class="bg-base-300/50 rounded-lg p-3 space-y-2 font-mono text-sm"
      data-testid="screen-status"
    >
      <Show when={s() === null}>
        <div class="flex items-center gap-2 text-base-content/40 text-xs">
          <span class="loading loading-dots loading-xs" />
          Awaiting screener…
        </div>
      </Show>

      <Show when={status() === "pending"}>
        <div class="flex items-center gap-2 text-base-content/50 text-xs">
          <span class="loading loading-ring loading-xs" />
          Queued for discovery…
        </div>
      </Show>

      <Show when={status() === "screening"}>
        <div class="flex items-center gap-2 text-warning text-xs">
          <span class="loading loading-spinner loading-xs" />
          Discovering companies…
        </div>
      </Show>

      <Show when={status() === "analyzing"}>
        <div class="space-y-2">
          <div class="flex items-center gap-2 text-info text-xs">
            <span class="loading loading-bars loading-xs" />
            Found {s()?.universe.length ?? 0} companies — running debate…
          </div>
          <Show when={(s()?.universe.length ?? 0) > 0}>
            <div class="flex flex-wrap gap-1 pt-1">
              <For each={s()?.universe ?? []}>
                {(ticker) => (
                  <span class="badge badge-sm badge-outline font-mono text-success text-xs">
                    {ticker}
                  </span>
                )}
              </For>
            </div>
          </Show>
        </div>
      </Show>

      <Show when={status() === "complete"}>
        <div class="flex items-center gap-2 text-success text-xs">
          <svg
            xmlns="http://www.w3.org/2000/svg"
            class="w-3.5 h-3.5"
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
          >
            <path
              stroke-linecap="round"
              stroke-linejoin="round"
              stroke-width="2"
              d="M5 13l4 4L19 7"
            />
          </svg>
          Complete — {s()?.universe.length ?? 0} ticker
          {(s()?.universe.length ?? 0) !== 1 ? "s" : ""} analyzed
        </div>
      </Show>

      <Show when={status() === "failed"}>
        <div class="flex items-center gap-2 text-error text-xs">
          <svg
            xmlns="http://www.w3.org/2000/svg"
            class="w-3.5 h-3.5"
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
          Screen step failed — no universe discovered
        </div>
      </Show>

      <Show when={status() === "stalled"}>
        <div class="flex items-center gap-2 text-warning text-xs">
          <svg
            xmlns="http://www.w3.org/2000/svg"
            class="w-3.5 h-3.5"
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
          >
            <path
              stroke-linecap="round"
              stroke-linejoin="round"
              stroke-width="2"
              d="M12 9v2m0 4h.01"
            />
          </svg>
          Stalled — universe committed but batch aborted
        </div>
      </Show>

      <Show when={s() !== null && status() === "unknown"}>
        <div class="text-base-content/30 text-xs">No companies discovered yet</div>
      </Show>
    </div>
  );
}

// ── Queue status ───────────────────────────────────────────────────────────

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
