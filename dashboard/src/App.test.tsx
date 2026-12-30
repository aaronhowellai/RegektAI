import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App, CONNECTOR_LABELS, formatConnectorName } from "./App";
import type { DashboardMetrics } from "./types";

const MOCK_METRICS: DashboardMetrics = {
  generated_at: "2026-12-07 18:00 UTC",
  data_source: "run_logs (1 file)",
  fx_usd_to_gbp: 0.8,
  fx_source: "ECB (frankfurter.app)",
  lead_model_label: "gpt-6-luna:low",
  backup_model_label: "muse-ember:low",
  lead_cost_per_100_usd: 0.02,
  backup_cost_per_100_usd: 0.034,
  min_score_threshold: 70.0,
  daily_cap: 12,
  max_llm_candidates_per_run: 50,
  schedule_summary: "Mon, Tue, Wed, Thu, Fri at 07:30 Europe/London",
  allowed_locations: ["London", "Bristol", "Cambridge", "UK Remote", "EMEA Remote"],
  total_boards: 190,
  total_connectors: 11,
  total_screened_jds: 639,
  total_returned_jds: 38,
  pass_rate_pct: 5.9,
  avg_returned_score: 76.2,
  verticals: [
    {
      key: "previous_job_parity",
      label: "Previous-Job-Parity",
      description: "AI automation, workflow platforms, and developer tools",
      boards_count: 73,
      returned_count: 9,
      screened_count: 200,
      avg_score: 73.8,
      share_pct: 23.7,
    },
    {
      key: "junior_ai",
      label: "Early-Career UK",
      description: "Junior and early-career UK AI, fintech, and product engineering",
      boards_count: 58,
      returned_count: 10,
      screened_count: 210,
      avg_score: 70.7,
      share_pct: 26.3,
    },
    {
      key: "ai_startup",
      label: "AI-Native Startups",
      description: "Applied AI, forward-deployed, and full-stack LLM product teams",
      boards_count: 59,
      returned_count: 19,
      screened_count: 229,
      avg_score: 80.2,
      share_pct: 50.0,
    },
  ],
  connectors: [
    { ats: "ashby", boards_count: 94, returned_count: 20, companies: ["Anthropic", "Linear", "OpenAI"] },
    { ats: "greenhouse", boards_count: 68, returned_count: 14, companies: ["Monzo", "Stripe"] },
  ],
  rubric_weights: [
    { key: "core_skills", label: "Core Skills Match", weight: 55 },
    { key: "title_fit", label: "Target Title Fit", weight: 20 },
    { key: "secondary_skills", label: "Secondary Skills", weight: 15 },
    { key: "location", label: "UK / Regional Remote Fit", weight: 10 },
  ],
  ko_penalties: [
    { rule: "Seniority/YoE", penalty: 15 },
    { rule: "Security Clearance", penalty: 35 },
  ],
  fp_rescue_rules: [{ title: "OR-list languages", detail: "Accepts any listed language", badge: "Rescued" }],
  hard_ko_rules: [{ title: "Seniority / YoE ceiling", detail: "Exceeds max YoE", badge: "-15 to -22 pts · <= 40" }],
  model_evals: [
    {
      model_label: "gpt-6-luna:low",
      model_id: "openai/gpt-6-luna",
      reasoning_effort: "low",
      role: "Lead Agent",
      composite_quality: 0.966,
      gate_f1_70: 1.0,
      hard_ko_leak_rate: 0.0,
      fp_rescue_rate: 1.0,
      band_accuracy: 0.66,
      spearman_rho: 0.827,
      borderline_flip_rate: 0.0,
      schema_compliance: 1.0,
      cost_per_100_usd: 0.02,
      p50_latency_s: 3.04,
      p95_latency_s: 3.61,
      pareto_cost: true,
    },
    {
      model_label: "muse-ember:low",
      model_id: "meta/muse-ember",
      reasoning_effort: "low",
      role: "Backup Agent",
      composite_quality: 0.972,
      gate_f1_70: 1.0,
      hard_ko_leak_rate: 0.0,
      fp_rescue_rate: 1.0,
      band_accuracy: 0.72,
      spearman_rho: 0.789,
      borderline_flip_rate: 0.1,
      schema_compliance: 1.0,
      cost_per_100_usd: 0.034,
      p50_latency_s: 1.9,
      p95_latency_s: 3.8,
      pareto_cost: true,
    },
  ],
};

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("RegektAI Dashboard", () => {
  it("defaults to GBP, switches to USD, and supports progressive disclosure tabs", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce({
      ok: true,
      json: async () => MOCK_METRICS,
    } as Response);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId("kpi-cost")).toHaveTextContent("£0.016");
    });

    expect(screen.getByTestId("kpi-boards")).toHaveTextContent("190");
    expect(screen.getByTestId("kpi-avg-score")).toHaveTextContent("76.2");
    expect(screen.getByRole("link", { name: "Evaluation" })).toBeInTheDocument();

    // Switch currency from GBP to USD
    fireEvent.change(screen.getByLabelText("Currency"), { target: { value: "USD" } });
    expect(screen.getByTestId("kpi-cost")).toHaveTextContent("$0.020");

    // Progressive disclosure: expand companies
    expect(screen.queryByText("Anthropic")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "View companies" }));
    expect(screen.getByText("Anthropic")).toBeInTheDocument();

    // Progressive disclosure: switch Evaluation tabs
    expect(screen.getByText("Core Skills Match")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "KO Rules" }));
    expect(screen.getByText("OR-list languages")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Model Evals" }));
    expect(screen.getByText("muse-ember:low")).toBeInTheDocument();
  });

  it("formats all known connectors and title-cases unknown multi-underscore fallbacks", () => {
    expect(formatConnectorName("web_search_direct")).toBe("Web Search Direct");
    expect(formatConnectorName("rippling")).toBe("Rippling");
    expect(formatConnectorName("bamboohr")).toBe("BambooHR");
    expect(formatConnectorName("google_jobs")).toBe("Google Jobs");
    expect(formatConnectorName("google_careers")).toBe("Google Careers");
    expect(formatConnectorName("amazon_jobs")).toBe("Amazon Jobs");
    expect(formatConnectorName("apple_jobs")).toBe("Apple Jobs");
    expect(formatConnectorName("netflix_jobs")).toBe("Netflix Jobs");
    expect(formatConnectorName("sitemap_careers")).toBe("Sitemap Careers");
    expect(formatConnectorName("workday")).toBe("Workday");
    expect(formatConnectorName("breezy")).toBe("Breezy HR");
    expect(formatConnectorName("gem")).toBe("Gem");
    expect(formatConnectorName("polymer")).toBe("Polymer");
    expect(Object.keys(CONNECTOR_LABELS)).toHaveLength(24);
    expect(formatConnectorName("custom_multi_part_ats")).toBe("Custom Multi Part Ats");
  });

  it("defers the loading state-box for 250ms to prevent flicker on warm loads", () => {
    vi.useFakeTimers();
    vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));

    render(<App />);
    expect(screen.queryByText("Loading telemetry...")).not.toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(249);
    });
    expect(screen.queryByText("Loading telemetry...")).not.toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(screen.getByRole("status")).toHaveTextContent("Loading telemetry...");
  });
});
