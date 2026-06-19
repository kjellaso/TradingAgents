import { JSX, Show } from "solid-js";

/**
 * Friendly inline error card shown when an API call fails (e.g. the Python
 * backend isn't running) — instead of letting the fetch error bubble up and
 * blank the whole app. Optionally offers a retry.
 */
export function ErrorState(props: {
  error?: unknown;
  onRetry?: () => void;
  title?: string;
}): JSX.Element {
  const message = () => {
    const e = props.error;
    const raw = e instanceof Error ? e.message : e ? String(e) : "";
    // "Failed to fetch" / "Load failed" → backend unreachable.
    if (!raw || /failed to fetch|load failed|networkerror/i.test(raw)) {
      return "Couldn't reach the API. Is the backend running on http://localhost:8000?";
    }
    return raw;
  };

  return (
    <div
      class="card bg-base-200 border border-error/40 shadow-xl"
      role="alert"
      data-testid="error-state"
    >
      <div class="card-body items-center text-center gap-3 py-10">
        <span class="text-error font-display font-bold tracking-wide">
          {props.title ?? "Couldn't load data"}
        </span>
        <code class="text-xs font-mono text-base-content/60 max-w-md break-words">
          {message()}
        </code>
        <Show when={props.onRetry}>
          <button
            class="btn btn-sm btn-outline btn-error font-mono mt-1"
            onClick={() => props.onRetry?.()}
            data-testid="error-retry"
          >
            ↻ Retry
          </button>
        </Show>
      </div>
    </div>
  );
}
