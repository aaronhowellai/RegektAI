export type CurrencyCode = "GBP" | "USD";

export interface VerticalMetric {
  key: "previous_job_parity" | "junior_ai" | "ai_startup" | string;
  label: string;
  description: string;
  boards_count: number;
  returned_count: number;
  screened_count: number;
  avg_score: number | null;
  share_pct: number;
}

export interface ConnectorMetric {
  ats: string;
  boards_count: number;
  returned_count: number;
  companies: string[];
}

export interface ModelEvalRow {
  model_label: string;
  model_id: string;
  reasoning_effort: string;
  role: string;
  composite_quality: number;
  gate_f1_70: number;
  hard_ko_leak_rate: number;
  fp_rescue_rate: number;
  band_accuracy: number;
  spearman_rho: number;
  borderline_flip_rate: number;
  schema_compliance: number;
  cost_per_100_usd: number;
  p50_latency_s: number;
  p95_latency_s: number;
  pareto_cost: boolean;
}

export interface RubricComponent {
  key: string;
  label: string;
  weight: number;
}

export interface KORule {
  rule: string;
  penalty: number;
}

export interface PolicyRuleItem {
  title: string;
  detail: string;
  badge: string;
}

export interface DashboardMetrics {
  generated_at: string;
  data_source: string;
  fx_usd_to_gbp: number;
  fx_source: string;
  lead_model_label: string;
  backup_model_label: string;
  lead_cost_per_100_usd: number;
  backup_cost_per_100_usd: number;
  min_score_threshold: number;
  daily_cap: number;
  max_llm_candidates_per_run: number;
  schedule_summary: string;
  allowed_locations: string[];
  total_boards: number;
  total_connectors: number;
  total_screened_jds: number;
  total_returned_jds: number;
  pass_rate_pct: number;
  avg_returned_score: number | null;
  verticals: VerticalMetric[];
  connectors: ConnectorMetric[];
  rubric_weights: RubricComponent[];
  ko_penalties: KORule[];
  fp_rescue_rules: PolicyRuleItem[];
  hard_ko_rules: PolicyRuleItem[];
  model_evals: ModelEvalRow[];
}
