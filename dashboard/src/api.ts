import type { CurrencyCode, DashboardMetrics } from "./types";

export async function fetchDashboardMetrics(): Promise<DashboardMetrics> {
  const resp = await fetch("/api/metrics", {
    headers: { Accept: "application/json" },
  });
  if (!resp.ok) {
    throw new Error(`Metrics API returned ${resp.status}`);
  }
  return (await resp.json()) as DashboardMetrics;
}

export function formatCostPer100(
  costUsd: number,
  currency: CurrencyCode,
  fxUsdToGbp: number,
): string {
  const converted = currency === "GBP" ? costUsd * fxUsdToGbp : costUsd;
  const symbol = currency === "GBP" ? "£" : "$";
  const decimals = converted < 0.1 ? 3 : 2;
  return `${symbol}${converted.toFixed(decimals)}`;
}
