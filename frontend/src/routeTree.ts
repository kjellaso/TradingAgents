/**
 * Manual route tree for TanStack Solid Router (SPA mode).
 */
import { createRootRoute, createRoute } from "@tanstack/solid-router";
import { RootLayout } from "./components/RootLayout";
import { PortfolioView } from "./components/PortfolioView";
import { PerformanceView } from "./components/PerformanceView";
import { TradesView } from "./components/TradesView";
import { AnalyzeView } from "./components/AnalyzeView";
import { BacktestView } from "./components/BacktestView";

const rootRoute = createRootRoute({ component: RootLayout });

const portfolioRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  component: PortfolioView,
});

const performanceRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/performance",
  component: PerformanceView,
});

const tradesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/trades",
  component: TradesView,
});

const analyzeRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/analyze",
  component: AnalyzeView,
});

const backtestRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/backtest",
  component: BacktestView,
});

export const routeTree = rootRoute.addChildren([
  portfolioRoute,
  performanceRoute,
  tradesRoute,
  analyzeRoute,
  backtestRoute,
]);
