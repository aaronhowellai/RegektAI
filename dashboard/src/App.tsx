import { useEffect, useState } from "react";
import { fetchDashboardMetrics, formatCostPer100 } from "./api";
import type { CurrencyCode, DashboardMetrics } from "./types";

type EvalTab = "rubric" | "ko" | "models";

export const CONNECTOR_LABELS: Record<string, string> = {
  ashby: "Ashby",
  greenhouse: "Greenhouse",
  lever: "Lever",
  workable: "Workable",
  pinpoint: "Pinpoint",
  smartrecruiters: "SmartRecruiters",
  teamtailor: "Teamtailor",
  recruitee: "Recruitee",
  personio: "Personio",
  rippling: "Rippling",
  bamboohr: "BambooHR",
  workday: "Workday",
  breezy: "Breezy HR",
  gem: "Gem",
  polymer: "Polymer",
  hn_hiring: "HN Who is Hiring",
  remotive: "Remotive",
  web_search_direct: "Web Search Direct",
  google_jobs: "Google Jobs",
  google_careers: "Google Careers",
  amazon_jobs: "Amazon Jobs",
  apple_jobs: "Apple Jobs",
  netflix_jobs: "Netflix Jobs",
  sitemap_careers: "Sitemap Careers",
};

export function formatConnectorName(ats: string): string {
  const mapped = CONNECTOR_LABELS[ats];
  if (mapped) return mapped;
  return ats.replaceAll("_", " ").replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function InfoIcon() {
  return (
    <svg
      className="info-icon"
      width="1em"
      height="1em"
      viewBox="0 0 24 24"
      fill="currentColor"
      aria-hidden="true"
    >
      <path d="M13 12a1 1 0 1 0-2 0v4a1 1 0 1 0 2 0v-4Zm-1-2.5A1.25 1.25 0 1 0 12 7a1.25 1.25 0 0 0 0 2.5Z" />
      <path
        fillRule="evenodd"
        d="M12 2C6.477 2 2 6.477 2 12s4.477 10 10 10 10-4.477 10-10S17.523 2 12 2ZM4 12a8 8 0 1 1 16 0 8 8 0 0 1-16 0Z"
        clipRule="evenodd"
      />
    </svg>
  );
}

function verticalSegmentClass(key: string): string {
  if (key === "previous_job_parity") return "bar-seg-parity";
  if (key === "junior_ai") return "bar-seg-junior";
  return "bar-seg-startup";
}

function verticalDotClass(key: string): string {
  if (key === "previous_job_parity") return "dot dot-parity";
  if (key === "junior_ai") return "dot dot-junior";
  return "dot dot-startup";
}

const LOADING_DELAY_MS = 250;

export function App() {
  const [metrics, setMetrics] = useState<DashboardMetrics | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showLoading, setShowLoading] = useState(false);
  const [currency, setCurrency] = useState<CurrencyCode>("GBP");
  const [evalTab, setEvalTab] = useState<EvalTab>("rubric");
  const [showCompanies, setShowCompanies] = useState(false);

  useEffect(() => {
    let active = true;
    const timer = window.setTimeout(() => {
      if (active) setShowLoading(true);
    }, LOADING_DELAY_MS);
    fetchDashboardMetrics()
      .then((data) => {
        if (active) setMetrics(data);
      })
      .catch((err: unknown) => {
        if (active) setError(err instanceof Error ? err.message : "Failed to load metrics");
      })
      .finally(() => {
        window.clearTimeout(timer);
      });
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, []);

  const maxConnectorBoards = metrics
    ? Math.max(1, ...metrics.connectors.map((c) => c.boards_count))
    : 1;

  return (
    <div className="app-shell">
      <header className="topbar">
        <a href="#overview" className="brand-wordmark">
          RegektAI
        </a>

        <nav className="nav-pills" aria-label="Dashboard sections">
          <a href="#overview" className="nav-pill">
            Overview
          </a>
          <a href="#sources" className="nav-pill">
            Sources
          </a>
          <a href="#evaluation" className="nav-pill">
            Evaluation
          </a>
        </nav>

        <div className="topbar-controls">
          <label htmlFor="currency-select" className="sr-only" style={{ position: "absolute", width: 1, height: 1, overflow: "hidden" }}>
            Currency
          </label>
          <div className="select-wrap">
            <select
              id="currency-select"
              aria-label="Currency"
              className="currency-select mono"
              value={currency}
              onChange={(e) => setCurrency(e.target.value as CurrencyCode)}
            >
              <option value="GBP">GBP (£)</option>
              <option value="USD">USD ($)</option>
            </select>
            <svg
              className="select-chevron"
              width="12"
              height="12"
              viewBox="0 0 12 12"
              fill="none"
              aria-hidden="true"
            >
              <path
                d="M2.5 4.5L6 8L9.5 4.5"
                stroke="currentColor"
                strokeWidth="1.5"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          </div>
        </div>
      </header>

      {error && (
        <div className="state-box" role="alert">
          Unable to load dashboard telemetry: {error}
        </div>
      )}

      {!error && !metrics && showLoading && (
        <div className="state-box" role="status" aria-live="polite">
          Loading telemetry...
        </div>
      )}

      {metrics && (
        <main className="scroll-stack">
          {/* Band 1: Overview */}
          <section id="overview" aria-labelledby="overview-heading">
            <div className="band-header">
              <h1 id="overview-heading">Pipeline telemetry</h1>
              <p className="band-lead">
                Live sourcing span, verification economics, and scoring distribution for UK and regional remote engineering roles.
              </p>
            </div>

            <div className="kpi-grid">
              <article className="surface-card">
                <div className="kpi-label">Cost per 100 jobs</div>
                <div className="kpi-value mono" data-testid="kpi-cost">
                  {formatCostPer100(metrics.lead_cost_per_100_usd, currency, metrics.fx_usd_to_gbp)}
                </div>
                <div className="kpi-sub">
                  <InfoIcon />
                  <span>
                    {metrics.lead_model_label} · {metrics.backup_model_label}{" "}
                    <span className="mono">
                      {formatCostPer100(metrics.backup_cost_per_100_usd, currency, metrics.fx_usd_to_gbp)}
                    </span>
                  </span>
                </div>
              </article>

              <article className="surface-card">
                <div className="kpi-label">Sources Monitored</div>
                <div className="kpi-value mono" data-testid="kpi-boards">
                  {metrics.total_boards}
                </div>
                <div className="kpi-sub">
                  <InfoIcon />
                  <span>Across {metrics.total_connectors} ATS &amp; feed connectors</span>
                </div>
              </article>

              <article className="surface-card">
                <div className="kpi-label">Avg. Score</div>
                <div className="kpi-value mono" data-testid="kpi-avg-score">
                  {metrics.avg_returned_score !== null ? metrics.avg_returned_score.toFixed(1) : "—"}
                </div>
                <div className="kpi-sub">
                  <InfoIcon />
                  <span>
                    Gate threshold &gt;= <span className="mono">{metrics.min_score_threshold.toFixed(1)}</span> · Cap{" "}
                    <span className="mono">{metrics.daily_cap}/day</span>
                  </span>
                </div>
              </article>

              <article className="surface-card">
                <div className="kpi-label">Screened</div>
                <div className="kpi-value mono" data-testid="kpi-returned">
                  {metrics.total_returned_jds} / {metrics.total_screened_jds}
                </div>
                <div className="kpi-sub">
                  <InfoIcon />
                  <span>
                    <span className="mono">{metrics.pass_rate_pct.toFixed(1)}%</span> pass rate
                  </span>
                </div>
              </article>
            </div>
          </section>

          {/* Band 2: Sources & Vertical Distribution */}
          <section id="sources" aria-labelledby="sources-heading">
            <div className="band-header">
              <h2 id="sources-heading">Where jobs come from</h2>
              <p className="band-lead">
                Breakdown across the three target verticals and verified public ATS endpoints.
              </p>
            </div>

            <div className="two-col">
              <article className="surface-card">
                <div className="card-title-row">
                  <h3>Distribution by vertical</h3>
                  <span className="card-sub mono">
                    {metrics.total_returned_jds > 0
                      ? `${metrics.total_returned_jds} ${metrics.total_returned_jds === 1 ? "job" : "jobs"} returned`
                      : `${metrics.total_boards} ${metrics.total_boards === 1 ? "board" : "boards"}`}
                  </span>
                </div>

                <div className="stacked-bar" aria-label="Vertical distribution bar">
                  {metrics.verticals.map((v) => (
                    <div
                      key={v.key}
                      className={verticalSegmentClass(v.key)}
                      style={{ width: `${Math.max(v.share_pct, 2)}%` }}
                      title={`${v.label}: ${v.share_pct}%`}
                    />
                  ))}
                </div>

                <div className="vertical-list">
                  {metrics.verticals.map((v) => (
                    <div key={v.key} className="vertical-row">
                      <div className="vertical-left">
                        <span className={verticalDotClass(v.key)} />
                        <div>
                          <div className="vertical-name">{v.label}</div>
                          <div className="vertical-desc">{v.description}</div>
                        </div>
                      </div>
                      <div className="vertical-metrics">
                        <div className="vertical-count mono">
                          {v.returned_count} ({v.share_pct.toFixed(1)}%)
                        </div>
                        <div className="vertical-meta mono">
                          {v.boards_count} boards · avg {v.avg_score !== null ? v.avg_score.toFixed(1) : "—"}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </article>

              <article className="surface-card">
                <div className="card-title-row">
                  <h3>ATS &amp; curated feed sources</h3>
                  <button
                    type="button"
                    className="disclosure-btn"
                    aria-expanded={showCompanies}
                    onClick={() => setShowCompanies((prev) => !prev)}
                  >
                    {showCompanies ? "Hide companies" : "View companies"}
                  </button>
                </div>

                <div className="connector-list">
                  {metrics.connectors.map((c) => (
                    <div key={c.ats} className="connector-item">
                      <div className="connector-top">
                        <span className="connector-name">{formatConnectorName(c.ats)}</span>
                        <span className="mono card-sub">
                          {c.boards_count} {c.boards_count === 1 ? "board" : "boards"}
                          {c.returned_count > 0 ? ` · ${c.returned_count} returned` : ""}
                        </span>
                      </div>
                      <div className="connector-bar-track">
                        <div
                          className="connector-bar-fill"
                          style={{ width: `${Math.max((c.boards_count / maxConnectorBoards) * 100, 3)}%` }}
                        />
                      </div>
                      {showCompanies && (
                        <div className="company-chips">
                          {c.companies.slice(0, 12).map((comp) => (
                            <span key={comp} className="company-chip">
                              {comp}
                            </span>
                          ))}
                          {c.companies.length > 12 && (
                            <span className="company-chip mono">+{c.companies.length - 12} more</span>
                          )}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </article>
            </div>
          </section>

          {/* Band 3: Evaluation */}
          <section id="evaluation" aria-labelledby="evaluation-heading">
            <div className="band-header">
              <h2 id="evaluation-heading">How scores are decided</h2>
              <p className="band-lead">
                Deterministic rubric pre-scoring followed by structured LLM verification with automatic OpenRouter circuit-breaker failover.
              </p>
            </div>

            <div className="stage-strip">
              <article className="surface-card">
                <div className="stage-step mono">Stage 1a</div>
                <div className="stage-title">Crawl &amp; Location Gate</div>
                <p className="stage-desc">
                  Filters {metrics.total_boards} sources to UK cities and regional remote ({metrics.allowed_locations.slice(0, 4).join(", ")}).
                </p>
              </article>

              <article className="surface-card">
                <div className="stage-step mono">Stage 1b</div>
                <div className="stage-title">Deterministic Rubric</div>
                <p className="stage-desc">
                  Scores skills, title fit, and location on a 100-point scale; queues top {metrics.max_llm_candidates_per_run} unseen candidates.
                </p>
              </article>

              <article className="surface-card">
                <div className="stage-step mono">Stage 2</div>
                <div className="stage-title">LLM Audit &amp; Failover</div>
                <p className="stage-desc">
                  Lead {metrics.lead_model_label} rescues false regex KOs and caps hidden KOs at &lt;= 40; fails over to {metrics.backup_model_label}.
                </p>
              </article>
            </div>

            <div className="tablist" role="tablist" aria-label="Evaluation details">
              <button
                type="button"
                role="tab"
                className="tab-btn"
                aria-selected={evalTab === "rubric"}
                onClick={() => setEvalTab("rubric")}
              >
                Rubric Weights
              </button>
              <button
                type="button"
                role="tab"
                className="tab-btn"
                aria-selected={evalTab === "ko"}
                onClick={() => setEvalTab("ko")}
              >
                KO Rules
              </button>
              <button
                type="button"
                role="tab"
                className="tab-btn"
                aria-selected={evalTab === "models"}
                onClick={() => setEvalTab("models")}
              >
                Model Evals
              </button>
            </div>

            {evalTab === "rubric" && (
              <div className="surface-card" role="tabpanel">
                <div className="card-title-row">
                  <h3>Deterministic 100-point rubric</h3>
                  <span className="card-sub mono">Gate &gt;= {metrics.min_score_threshold.toFixed(1)}</span>
                </div>
                <div className="rubric-rows">
                  {metrics.rubric_weights.map((item) => (
                    <div key={item.key} className="rubric-row">
                      <span>{item.label}</span>
                      <div className="connector-bar-track">
                        <div className="connector-bar-fill" style={{ width: `${item.weight}%` }} />
                      </div>
                      <span className="mono" style={{ textAlign: "right" }}>
                        {item.weight.toFixed(0)} pts
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {evalTab === "ko" && (
              <div className="surface-card" role="tabpanel">
                <div className="ko-grid">
                  <div>
                    <div className="card-title-row">
                      <h3>False-positive rescues</h3>
                      <span className="card-sub">Stage 2 LLM overrides</span>
                    </div>
                    <div className="rule-stack">
                      {metrics.fp_rescue_rules.map((r) => (
                        <div key={r.title} className="rule-row">
                          <div>
                            <div className="rule-title">{r.title}</div>
                            <div className="rule-detail">{r.detail}</div>
                          </div>
                          <span className="rule-badge rule-badge-rescue">
                            <span className="rule-dot-rescue" aria-hidden="true" />
                            {r.badge}
                          </span>
                        </div>
                      ))}
                    </div>
                  </div>
                  <div>
                    <div className="card-title-row">
                      <h3>Hard KO gates</h3>
                      <span className="card-sub">Regex penalty · LLM cap</span>
                    </div>
                    <div className="rule-stack">
                      {metrics.hard_ko_rules.map((r) => (
                        <div key={r.title} className="rule-row">
                          <div>
                            <div className="rule-title">{r.title}</div>
                            <div className="rule-detail">{r.detail}</div>
                          </div>
                          <span className="rule-badge rule-badge-ko mono">{r.badge}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {evalTab === "models" && (
              <div className="surface-card" role="tabpanel">
                <div className="card-title-row">
                  <h3>Pareto verifier benchmark</h3>
                  <span className="card-sub mono">
                    FX {metrics.fx_usd_to_gbp.toFixed(4)} ({metrics.fx_source})
                  </span>
                </div>
                <div className="table-wrap">
                  <table className="eval-table">
                    <thead>
                      <tr>
                        <th>Model</th>
                        <th>Role</th>
                        <th>Gate F1</th>
                        <th>Hard-KO Leak</th>
                        <th>Schema OK</th>
                        <th>Cost / 100 jobs ({currency})</th>
                        <th>P95 Latency</th>
                      </tr>
                    </thead>
                    <tbody>
                      {metrics.model_evals.map((m) => (
                        <tr key={m.model_label}>
                          <td className="mono">{m.model_label}</td>
                          <td>
                            <span
                              className={`role-pill ${
                                m.role.startsWith("Lead")
                                  ? "role-pill-lead"
                                  : m.role.startsWith("Backup")
                                    ? "role-pill-backup"
                                    : ""
                              }`}
                            >
                              {m.role === "Lead"
                                ? "Lead Agent"
                                : m.role === "Backup"
                                  ? "Backup Agent"
                                  : m.role}
                            </span>
                          </td>
                          <td className="mono">{m.gate_f1_70.toFixed(3)}</td>
                          <td className="mono">{(m.hard_ko_leak_rate * 100).toFixed(1)}%</td>
                          <td className="mono">{(m.schema_compliance * 100).toFixed(0)}%</td>
                          <td className="mono">
                            {formatCostPer100(m.cost_per_100_usd, currency, metrics.fx_usd_to_gbp)}
                          </td>
                          <td className="mono">{m.p95_latency_s.toFixed(2)}s</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </section>
        </main>
      )}
    </div>
  );
}
