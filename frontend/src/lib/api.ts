/**
 * Thin API client for the TradingAgents Python JSON API.
 * All logic lives in the Python backend — this module is pure fetch wrappers.
 */

const API_BASE: string =
  import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";

async function get<T>(path: string, params?: Record<string, string>): Promise<T> {
  const url = new URL(`${API_BASE}${path}`);
  if (params) {
    Object.entries(params).forEach(([k, v]) => url.searchParams.set(k, v));
  }
  const res = await fetch(url.toString());
  if (!res.ok) throw new Error(`GET ${path} → ${res.status}`);
  return res.json() as Promise<T>;
}

async function post<T>(path: string, body?: unknown): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error(`POST ${path} → ${res.status}`);
  return res.json() as Promise<T>;
}

async function put<T>(path: string, body?: unknown): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    // Preserve the response body so callers can surface 422 detail messages.
    const detail = await res.text().catch(() => "");
    throw Object.assign(new Error(`PUT ${path} → ${res.status}`), {
      status: res.status,
      detail,
    });
  }
  return res.json() as Promise<T>;
}

// ── Types ──────────────────────────────────────────────────────────────────

export interface Holding {
  ticker: string;
  qty: number;
  cost_basis: number;
  price: number;
  value: number;
  weight: number;
  target_weight: number | null;
  unrealized_pnl: number;
}

export interface PortfolioResponse {
  paper: boolean;
  holdings: Holding[];
  cash: number;
  cash_weight: number;
  total_value: number;
}

export interface Trade {
  id: number;
  ts: string;
  ticker: string;
  side: "BUY" | "SELL";
  qty: number;
  price: number;
  cost: number;
}

export interface TradesResponse {
  trades: Trade[];
}

export interface ValuePoint {
  date: string;
  position_value: number;
  cash: number;
  total: number;
}

export interface PerformanceResponse {
  value_series: ValuePoint[];
  portfolio_returns: number[];
  benchmark_returns: (number | null)[];
  alpha: number | null;
  benchmark_ticker: string;
}

export interface QueueCounts {
  inbox: number;
  processing: number;
  done: number;
  failed: number;
}

export interface QueueResponse {
  queue: QueueCounts;
}

export interface AnalyzeResponse {
  status: string;
  batch_id: string;
  strategy: string;
  // Legacy (held∪watchlist) mode only:
  n_universe?: number;
  // Screen mode only (POST /analyze with a theme selection):
  mode?: "screen";
  themes?: string[];
  exchanges?: string[];
  cap?: number;
}

export interface StrategiesResponse {
  strategies: string[];
  default: string;
}

export interface BacktestRun {
  run_id: string;
  strategy: string;
  start_date: string;
  end_date: string;
  step_days: number;
  universe: string[];
  start_value: number;
  end_value: number;
  total_return: number;
  created_at: string;
}

export interface BacktestEquityPoint {
  date: string;
  total_value: number;
  cash: number;
  holdings: Record<string, number>;
}

export interface BacktestsResponse {
  runs: BacktestRun[];
}

export interface BacktestEquityResponse {
  run_id: string;
  equity: BacktestEquityPoint[];
}

export interface ExchangeOption {
  code: string;
  display: string;
}

export interface UniverseResponse {
  themes: string[];
  exchanges: string[];
  cap: number;
  available_themes: string[];
  available_exchanges: ExchangeOption[];
}

export interface ScreenResult {
  ticker: string;
  theme: string;
  exchange: string;
  rationale: string;
}

export interface ScreenResponse {
  batch_id: string;
  status: string;
  universe: string[];
  results: ScreenResult[];
}

// ── Endpoint wrappers ──────────────────────────────────────────────────────

export const apiGetPortfolio = () => get<PortfolioResponse>("/portfolio");

export const apiGetTrades = (limit = 100) =>
  get<TradesResponse>("/trades", { limit: String(limit) });

export const apiGetPerformance = (days = 30) =>
  get<PerformanceResponse>("/performance", { days: String(days) });

export const apiGetQueue = () => get<QueueResponse>("/queue");

export const apiGetStrategies = () => get<StrategiesResponse>("/strategies");

export const apiPostAnalyze = (strategy?: string) =>
  post<AnalyzeResponse>(strategy ? `/analyze?strategy=${encodeURIComponent(strategy)}` : "/analyze");

export const apiGetBacktests = () => get<BacktestsResponse>("/backtests");

export const apiGetBacktestEquity = (runId: string) =>
  get<BacktestEquityResponse>(`/backtests/${encodeURIComponent(runId)}/equity`);

export const apiGetUniverse = () => get<UniverseResponse>("/universe");

export const apiPutUniverse = (body: {
  themes: string[];
  exchanges: string[];
  cap: number;
}) => put<UniverseResponse>("/universe", body);

export const apiGetScreen = (batchId: string) =>
  get<ScreenResponse>(`/screen/${encodeURIComponent(batchId)}`);
