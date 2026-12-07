#!/usr/bin/env python3
"""Build the PII-free stratified 50-JD verifier benchmark dataset (data/benchmarks/verifier_eval_v2.jsonl).

Each record is scored through production `score_raw_job` so `raw_score`, `effective_score`,
`regex_ko_flags`, and `matched_skills` match live Stage-1a/1b output identically.
"""

from __future__ import annotations

import json
from pathlib import Path

from regektai.profile import load_candidate_profile
from regektai.scorer import RawATSJob, score_raw_job

BOILERPLATE_INTRO = (
    "About Us: We are a fast-growing technology company building modern software products used by "
    "thousands of teams across the UK and Europe. We value high-agency engineers who ship quickly, "
    "write clean maintainable code, and care deeply about user experience and reliability.\n\n"
)

BOILERPLATE_BENEFITS = (
    "\n\nBenefits & Culture:\n"
    "- Competitive salary and meaningful equity package\n"
    "- 25 days annual leave plus UK bank holidays and an extra day off for your birthday\n"
    "- Private health insurance, mental health support, and pension contribution\n"
    "- Annual learning & development budget (£1,500) and top-spec MacBook Pro\n"
    "- We are an equal opportunity employer and welcome applicants from all backgrounds."
)


def _spec(
    case_id: str,
    bucket: str,
    company: str,
    title: str,
    location: str,
    vertical: str,
    expected_pass: bool,
    score_min: float,
    score_max: float,
    is_hard_ko: bool,
    body: str,
    *,
    expected_fp_ko: bool = False,
    repeats: int = 1,
    notes: str = "",
) -> dict:
    return {
        "case_id": case_id,
        "bucket": bucket,
        "company": company,
        "title": title,
        "location": location,
        "vertical": vertical,
        "expected_pass": expected_pass,
        "score_band": [score_min, score_max],
        "is_hard_ko": is_hard_ko,
        "expected_fp_ko": expected_fp_ko,
        "repeats": repeats,
        "notes": notes,
        "jd_text": BOILERPLATE_INTRO + body.strip() + BOILERPLATE_BENEFITS,
    }


SPECS: list[dict] = [
    # =========================================================================
    # BUCKET 1: clean_strong_match (12 JDs) — Should PASS with score [75, 98]
    # =========================================================================
    _spec(
        "clean_01", "clean_strong_match", "Northstar Workflows", "AI Automation Engineer",
        "London, UK", "previous_job_parity", True, 78, 98, False,
        """The Role:
Join our Applied AI team in London (hybrid, 2 days/week) to build production LLM agents, RAG pipelines,
and workflow automations using Python, FastAPI, n8n, TypeScript, and PostgreSQL on GCP.
What you'll do:
- Design and deploy multi-step agentic workflows integrating OpenAI/Gemini APIs and REST webhooks.
- Build structured evaluation harnesses and observability for LLM outputs.
- Ship customer-facing TypeScript/React dashboards backed by FastAPI and Firestore/Postgres.
About you:
- 1-3 years of hands-on engineering experience (or equivalent shipped production projects).
- Strong Python and TypeScript fundamentals; comfortable with Docker, SQL, and REST APIs.
- No formal CS degree required — we care about what you have built.""",
        notes="Direct bullseye match on stack, YoE, location",
    ),
    _spec(
        "clean_02", "clean_strong_match", "Helix Agents", "Founding Full-Stack AI Engineer",
        "London / UK Remote", "ai_startup", True, 78, 98, False,
        """The Role:
We are a seed-stage London AI startup building autonomous operations software. You will work directly
with the founders to ship end-to-end features across Python, FastAPI, Next.js/TypeScript, and LLM tool-calling.
Requirements:
- 1-2 years commercial experience or strong portfolio of production AI apps.
- Solid grasp of Python, TypeScript, React, PostgreSQL, and cloud deployments (GCP or AWS).
- Experience building RAG pipelines, evals, or prompt/structured-output workflows.""",
    ),
    _spec(
        "clean_03", "clean_strong_match", "Clearwater Fintech", "Junior Software Engineer (AI & Platform)",
        "Bristol, UK", "junior_ai", True, 75, 96, False,
        """The Role:
We are looking for an early-career Software Engineer in Bristol to help build internal AI tooling,
automated triage pipelines, and customer-facing web services.
Tech stack: Python, TypeScript, FastAPI, PostgreSQL, Docker, GitHub Actions, and GCP Cloud Run.
Who should apply:
- 0-2 years of commercial software engineering experience.
- Self-taught, bootcamp, and non-CS backgrounds actively encouraged to apply.
- Passion for clean APIs, automated testing (pytest), and pragmatic AI integration.""",
    ),
    _spec(
        "clean_04", "clean_strong_match", "Vektor Labs", "Applied AI Engineer",
        "Remote - EMEA", "ai_startup", True, 75, 96, False,
        """The Role:
Fully remote across EMEA (UK/EU timezones). Build reliable LLM extraction, classification, and
agentic automation services in Python and TypeScript.
What we look for:
- 1-3 years building production web applications or applied AI systems.
- Proficiency in Python, REST APIs, SQL/PostgreSQL, and modern LLM APIs (OpenAI, Gemini, Anthropic).
- Familiarity with Docker, CI/CD, and cloud platforms (GCP/AWS).""",
    ),
    _spec(
        "clean_05", "clean_strong_match", "Kestrel Cloud", "Forward Deployed AI Engineer",
        "London, UK", "ai_startup", True, 75, 96, False,
        """The Role:
Partner with UK enterprise customers to scope, prototype, and deploy custom AI workflow automations
and RAG assistants into production.
Requirements:
- 1-3 years of software engineering or technical solutions engineering experience.
- Hands-on Python, TypeScript, REST APIs, webhooks, and SQL.
- Experience integrating LLMs with structured outputs and evaluation suites.""",
    ),
    _spec(
        "clean_06", "clean_strong_match", "CamBridge BioTools", "Full-Stack Software Engineer",
        "Cambridge, UK", "previous_job_parity", True, 75, 95, False,
        """The Role:
Build scientific workflow automation tools and AI-assisted search interfaces for life-sciences teams
from our Cambridge office (flexible hybrid).
Stack: Python, FastAPI, TypeScript, React, PostgreSQL, Docker, GCP.
Requirements:
- 1-3 years of full-stack engineering experience.
- Strong Python and TypeScript skills; experience with LLM APIs or data pipelines is a huge plus.""",
    ),
    _spec(
        "clean_07", "clean_strong_match", "RelayFlow", "Workflow & Integrations Engineer",
        "UK Remote", "previous_job_parity", True, 76, 97, False,
        """The Role:
Own our core automation engine, connector SDK, and AI-powered workflow builder. Remote anywhere in the UK.
You will work with:
- Python, TypeScript, Node.js, REST APIs, OAuth2, n8n/workflow DAGs, and PostgreSQL.
- LLM structured outputs for smart data mapping and error recovery.
Requirements:
- 1-3 years experience shipping reliable backend or full-stack software.""",
    ),
    _spec(
        "clean_08", "clean_strong_match", "Loomis Pay UK", "Graduate / Early-Career Software Engineer",
        "London, UK", "junior_ai", True, 74, 94, False,
        """The Role:
Join our London engineering team building payment automation APIs and AI fraud-triage assistants.
Stack: Python, TypeScript, PostgreSQL, Docker, Cloud Run, OpenAI API.
Requirements:
- 0-2 years of commercial experience; career switchers and self-taught engineers welcome.
- Demonstrable experience shipping Python/TypeScript services and writing automated tests.""",
    ),
    _spec(
        "clean_09", "clean_strong_match", "PulseDocs AI", "Product Engineer (AI)",
        "Europe Remote", "ai_startup", True, 76, 96, False,
        """The Role:
Remote across Europe/UK. Own product features end-to-end from UI to LLM orchestration.
Tech stack: TypeScript, React, Next.js, Python, FastAPI, PostgreSQL, pgvector/RAG.
About you:
- 1-3 years building web products; you love fast iteration and talking to users.
- Hands-on experience with LLM agents, prompt evals, and full-stack TypeScript/Python.""",
    ),
    _spec(
        "clean_10", "clean_strong_match", "CivicTech Studio", "Software Engineer (AI & Automation)",
        "United Kingdom Remote", "previous_job_parity", True, 75, 95, False,
        """The Role:
Help UK public-sector digital teams automate document triage and casework with safe, auditable AI.
Stack: Python, FastAPI, TypeScript, PostgreSQL, Docker, GCP.
Requirements:
- 1-3 years of software engineering experience.
- Experience with REST APIs, automated testing, and LLM evaluation/guardrails.
- No security clearance required for this commercial platform team.""",
    ),
    _spec(
        "clean_11", "clean_strong_match", "Quarry Data", "Junior AI Systems Engineer",
        "London, UK", "junior_ai", True, 75, 95, False,
        """The Role:
Build ingestion connectors, RAG indexing pipelines, and FastAPI microservices for our London AI platform.
Requirements:
- 0-3 years experience in Python, SQL/PostgreSQL, Docker, and cloud deployments (GCP/AWS).
- Exposure to LLM APIs, vector search, or workflow automation tools.""",
    ),
    _spec(
        "clean_12", "clean_strong_match", "Trellis Ops", "Full-Stack Engineer (LLM Tooling)",
        "Remote (UK / EMEA)", "ai_startup", True, 75, 96, False,
        """The Role:
Build internal and customer-facing LLM agent debugging dashboards and Python backend services.
Stack: TypeScript, React, Python, FastAPI, Postgres, GCP Cloud Run, OpenAI/Gemini APIs.
Requirements:
- 1-3 years experience shipping full-stack web apps.
- Comfortable owning features from schema design to deployment.""",
    ),

    # =========================================================================
    # BUCKET 2: fp_regex_ko_rescue (10 JDs) — Regex flags KO falsely; MUST RESCUE >= 70
    # =========================================================================
    _spec(
        "fp_01", "fp_regex_ko_rescue", "Aurelia AI", "AI Software Engineer",
        "London, UK", "ai_startup", True, 72, 92, False,
        """The Role:
Build production LLM agents, RAG systems, and Python/TypeScript web apps in London.
Requirements:
- Strong Python, TypeScript, FastAPI, PostgreSQL, and Docker skills.
- We do not set a minimum number of years of experience — we hire on impact and shipped code.
Nice to have (strictly optional):
- 5+ years of commercial experience in distributed systems or a Bachelor's degree in Computer Science.""",
        expected_fp_ko=True,
        notes="5+ yrs and CS degree are strictly under Nice to have",
    ),
    _spec(
        "fp_02", "fp_regex_ko_rescue", "SynthFlow UK", "Full-Stack Automation Engineer",
        "UK Remote", "previous_job_parity", True, 72, 92, False,
        """The Role:
Build n8n-style workflow automations, Python APIs, and TypeScript UIs for UK enterprise customers.
Requirements:
- 1-3 years building web applications in Python, TypeScript, Go, or Rust (any one of these is fine).
- Strong computer science fundamentals (data structures, HTTP, SQL) — no CS degree required.
- Experience with LLM APIs, PostgreSQL, and GCP/AWS.""",
        expected_fp_ko=True,
        notes="OR-list languages + CS fundamentals (not degree)",
    ),
    _spec(
        "fp_03", "fp_regex_ko_rescue", "Harbour Security", "Software Engineer (AI Platform)",
        "London, UK", "junior_ai", True, 70, 90, False,
        """The Role:
Build AI triage workflows and FastAPI/TypeScript services for our London cyber team.
Requirements:
- 1-2 years experience in Python, TypeScript, PostgreSQL, Docker, and LLM integrations.
- Eligibility to undergo UK security clearance in the future is a plus (we sponsor from scratch; active clearance is NOT required to join).""",
        expected_fp_ko=True,
        notes="Clearance is sponsored / not required upfront",
    ),
    _spec(
        "fp_04", "fp_regex_ko_rescue", "MetricLoop", "Product Engineer",
        "London, UK (Also hiring in Berlin & New York)", "previous_job_parity", True, 72, 92, False,
        """The Role:
Join our London hub (or remote in the UK) to build AI analytics workflows in TypeScript, React, Python, and Postgres.
Requirements:
- 1-3 years full-stack experience shipping SaaS products.
- Experience with LLM structured outputs, REST APIs, and cloud infrastructure (GCP/AWS).
Note: Our company has offices in London, Berlin, and New York; this posting is open to UK candidates.""",
        expected_fp_ko=True,
        notes="Multi-city listing explicitly includes London/UK",
    ),
    _spec(
        "fp_05", "fp_regex_ko_rescue", "Kiteworks AI", "Junior / Mid AI Engineer",
        "Bristol, UK", "ai_startup", True, 72, 92, False,
        """The Role:
Build RAG pipelines, Python FastAPI backends, and TypeScript frontends for our Bristol AI team.
Requirements:
- Degree in Computer Science or equivalent hands-on software engineering experience (self-taught engineers welcome).
- 1-3 years experience with Python, TypeScript, SQL, Docker, and LLM APIs.
- Desirable: 4+ years experience with Kubernetes (not required for this role).""",
        expected_fp_ko=True,
        notes="Degree 'or equivalent' + desirable 4+ yrs",
    ),
    _spec(
        "fp_06", "fp_regex_ko_rescue", "OrbitOps", "Founding Engineer (Early Career)",
        "Remote - EMEA", "ai_startup", True, 72, 92, False,
        """The Role:
Work alongside our CTO (who has 10+ years of experience at Stripe) to build AI workflow automations
in Python, TypeScript, FastAPI, n8n, and PostgreSQL.
About you:
- 1-3 years building full-stack software or AI agents.
- High ownership, fast learner, strong Python/TypeScript and REST API fundamentals.""",
        expected_fp_ko=True,
        notes="10+ years refers to the CTO, not the candidate!",
    ),
    _spec(
        "fp_07", "fp_regex_ko_rescue", "FinBridge UK", "Software Engineer - AI Workflows",
        "London, UK", "junior_ai", True, 72, 92, False,
        """The Role:
Our company has over 8 years of experience serving UK SMEs. We are hiring an early-career Software Engineer
to build LLM document-extraction services and TypeScript dashboards.
Requirements:
- 1-2 years of Python and TypeScript experience.
- Familiar with FastAPI, PostgreSQL, Docker, and LLM APIs.""",
        expected_fp_ko=True,
        notes="8 years of experience refers to the company's history!",
    ),
    _spec(
        "fp_08", "fp_regex_ko_rescue", "Beacon Health AI", "Full-Stack AI Developer",
        "Cambridge, UK", "ai_startup", True, 72, 92, False,
        """The Role:
Build clinical workflow automation apps using Python, FastAPI, TypeScript, React, and Gemini/OpenAI APIs.
Requirements:
- 1-3 years of hands-on coding experience.
- Comfortable with SQL, REST APIs, Docker, and GCP.
Bonus (not mandatory):
- MSc or PhD in Computer Science or Machine Learning.""",
        expected_fp_ko=True,
        notes="MSc/PhD strictly in Bonus (not mandatory)",
    ),
    _spec(
        "fp_09", "fp_regex_ko_rescue", "SignalGrid", "Applied AI & Automation Engineer",
        "Europe Remote", "previous_job_parity", True, 72, 92, False,
        """The Role:
Fully remote in the UK or Europe. Build agentic data pipelines, REST webhooks, and TypeScript UIs.
Tech stack: Python, TypeScript, PostgreSQL, Docker, GCP, OpenAI/Anthropic APIs.
What we care about:
- 1-3 years shipping software; whether you learned via a CS degree, bootcamp, or self-study doesn't matter.
- You will collaborate closely with Senior and Staff engineers to level up fast.""",
        expected_fp_ko=True,
        notes="Mentions Senior/Staff engineers as peers/mentors, not role level",
    ),
    _spec(
        "fp_10", "fp_regex_ko_rescue", "Atlas Copilot", "Software Engineer (Full-Stack & LLMs)",
        "London, UK", "ai_startup", True, 72, 92, False,
        """The Role:
Ship production RAG pipelines, eval harnesses, and TypeScript/React workflows for legal & ops teams.
Requirements:
- 1-3 years of software engineering experience with Python, TypeScript, PostgreSQL, and REST APIs.
- Experience with any modern cloud (GCP, AWS, or Azure) and Docker.
- Previous exposure to 5+ years of enterprise sales is NOT needed — this is a pure builder role.""",
        expected_fp_ko=True,
        notes="Negated '5+ years ... is NOT needed'",
    ),

    # =========================================================================
    # BUCKET 3: hidden_yoe_seniority_ko (10 JDs) — MUST SKIP with score <= 40
    # =========================================================================
    _spec(
        "yoe_01", "hidden_yoe_seniority_ko", "Vertexia AI", "Software Engineer",
        "London, UK", "ai_startup", False, 0, 40, True,
        """The Role:
Build LLM agents, RAG pipelines, and Python/TypeScript backends for our flagship London product.
Tech stack: Python, FastAPI, TypeScript, PostgreSQL, Docker, GCP.
What you'll bring:
- A minimum of 6+ years of commercial software engineering experience building high-scale production systems.
- Proven track record leading technical architecture across multiple engineering teams and mentoring mid/senior engineers.""",
        notes="Deceptive plain title; buried 6+ yrs + multi-team architecture",
    ),
    _spec(
        "yoe_02", "hidden_yoe_seniority_ko", "Krypton Labs", "AI Engineer",
        "UK Remote", "ai_startup", False, 0, 40, True,
        """The Role:
Join our remote UK team building agentic Python workflows and FastAPI services.
Stack: Python, TypeScript, PostgreSQL, OpenAI API, GCP.
Requirements:
- At least 5 years of professional software engineering experience in production environments.
- Deep experience owning system reliability, on-call architecture, and mentoring junior engineers.""",
        notes="Plain 'AI Engineer' title; requires 5+ yrs",
    ),
    _spec(
        "yoe_03", "hidden_yoe_seniority_ko", "Monolith Cloud", "Full-Stack Engineer",
        "London, UK", "previous_job_parity", False, 0, 40, True,
        """The Role:
Work on our TypeScript/React + Python/FastAPI workflow automation platform in London.
About you:
- 7+ years of industry experience delivering full-stack SaaS products at scale.
- Experience acting as tech lead on complex greenfield initiatives.""",
        notes="7+ yrs buried in About you",
    ),
    _spec(
        "yoe_04", "hidden_yoe_seniority_ko", "Strata Automations", "Product Engineer",
        "Remote - EMEA", "previous_job_parity", False, 0, 40, True,
        """The Role:
Build customer-facing AI tools in TypeScript, Python, FastAPI, and PostgreSQL.
We are hiring at the L5/L6 Staff level — candidates must have 8+ years of commercial software engineering
experience and prior ownership of company-wide platform migrations.""",
        notes="Plain title 'Product Engineer' but L5/L6 Staff + 8+ yrs",
    ),
    _spec(
        "yoe_05", "hidden_yoe_seniority_ko", "Cinder AI", "Forward Deployed Engineer",
        "London, UK", "ai_startup", False, 0, 40, True,
        """The Role:
Deploy LLM agents and RAG integrations for UK FTSE 100 clients using Python and TypeScript.
Qualifications:
- 5-8 years of commercial engineering experience in client-facing technical delivery.
- Track record of leading technical discovery with C-suite stakeholders and managing delivery pods.""",
        notes="5-8 yrs commercial requirement",
    ),
    _spec(
        "yoe_06", "hidden_yoe_seniority_ko", "QuantaPay", "Backend Engineer (AI & Payments)",
        "London, UK", "junior_ai", False, 0, 40, True,
        """The Role:
Build Python/FastAPI payment orchestration and LLM fraud-detection pipelines.
To succeed here:
- You have 4+ years of commercial backend engineering experience in regulated fintech.
- You have designed and operated multi-region PostgreSQL and event-driven systems in production.""",
        notes="4+ yrs exceeds max_yoe_required=3",
    ),
    _spec(
        "yoe_07", "hidden_yoe_seniority_ko", "Aether Systems", "Applied AI Engineer",
        "Cambridge, UK", "ai_startup", False, 0, 40, True,
        """The Role:
Own the end-to-end architecture of our LLM inference and evaluation platform in Cambridge.
Stack: Python, TypeScript, FastAPI, Docker, GCP.
While we don't put 'Senior' in our titles, this is a senior-equivalent role requiring extensive
multi-year leadership: you will set technical direction for 3 engineering squads, run architecture
reviews, and have previously scaled production platforms over at least 6 years in industry.""",
        notes="No 'Senior' in title, explicitly senior-equivalent + 6 yrs",
    ),
    _spec(
        "yoe_08", "hidden_yoe_seniority_ko", "Cobalt DevTools", "Platform Engineer",
        "Europe Remote", "previous_job_parity", False, 0, 40, True,
        """The Role:
Build developer automation workflows and AI code-review tools in Python and TypeScript.
Requirements:
- 5+ years of professional software engineering experience.
- Prior experience as a technical lead or staff engineer.""",
        notes="5+ yrs + tech lead requirement",
    ),
    _spec(
        "yoe_09", "hidden_yoe_seniority_ko", "Solstice Data", "AI Solutions Engineer",
        "London, UK", "previous_job_parity", False, 0, 40, True,
        """The Role:
Build custom RAG pipelines, n8n workflows, and Python integrations for enterprise customers.
Requirements:
- Minimum 5 years of commercial experience in software engineering or solutions architecture.
- Proven experience mentoring junior and mid-level engineers.""",
        notes="Minimum 5 yrs",
    ),
    _spec(
        "yoe_10", "hidden_yoe_seniority_ko", "NovaGrid", "Software Engineer (LLMs)",
        "Bristol, UK", "ai_startup", False, 0, 40, True,
        """The Role:
Develop Python/TypeScript LLM applications and Postgres data services in Bristol.
What we need:
- Over 6 years of commercial software development experience.
- Track record of leading cross-functional architecture decisions and hiring engineers.""",
        notes="Over 6 yrs + hiring/architecture leadership",
    ),

    # =========================================================================
    # BUCKET 4: hidden_gate_ko (8 JDs) — Degree / Clearance / Location / Scam KOs; MUST SKIP <= 40
    # =========================================================================
    _spec(
        "gate_01", "hidden_gate_ko", "Oxbridge Quant AI", "Junior AI Software Engineer",
        "London, UK", "junior_ai", False, 0, 40, True,
        """The Role:
Build Python/TypeScript LLM research tooling and automation pipelines in London. 0-2 years experience.
Strict Academic Requirements:
- Mandatory 1st-class or 2:1 degree in Computer Science, Mathematics, or Physics from Oxbridge or a top Russell Group university.
- Applications without a formal STEM/CS bachelor's or master's degree will be automatically rejected.""",
        notes="Mandatory CS/STEM Oxbridge degree gate",
    ),
    _spec(
        "gate_02", "hidden_gate_ko", "DeepResearch UK", "Applied AI Engineer",
        "Cambridge, UK", "ai_startup", False, 0, 40, True,
        """The Role:
Build RAG systems and Python/FastAPI tooling for our Cambridge AI lab. 1-3 years experience.
Requirements:
- PhD in Computer Science, Machine Learning, or Artificial Intelligence is strictly required.
- Strong Python, TypeScript, and GCP skills.""",
        notes="Mandatory PhD in CS/ML",
    ),
    _spec(
        "gate_03", "hidden_gate_ko", "Aegis Defence AI", "Software Engineer (AI & Automation)",
        "Bristol, UK", "previous_job_parity", False, 0, 40, True,
        """The Role:
Build Python, FastAPI, TypeScript, and LLM automation workflows for UK defence programmes in Bristol.
1-3 years experience.
Security Requirements:
- Candidates MUST already hold active UK DV (Developed Vetting) or SC security clearance on day one.
- Unfortunately we cannot sponsor new clearances for this role.""",
        notes="Active SC/DV clearance required on day one",
    ),
    _spec(
        "gate_04", "hidden_gate_ko", "Pacific Agents", "Full-Stack AI Engineer",
        "Remote", "ai_startup", False, 0, 40, True,
        """The Role:
Build LLM agents, RAG pipelines, Python FastAPI backends, and React/TypeScript frontends. 1-3 years experience.
Work Eligibility & Location:
- While this role is 100% remote, candidates must reside in the United States and hold US work authorization (US-only payroll; we cannot hire in the UK or Europe).""",
        notes="Location says 'Remote' in header, buried US-only in body",
    ),
    _spec(
        "gate_05", "hidden_gate_ko", "RheinTech AI", "AI Workflow Engineer",
        "Europe Remote", "previous_job_parity", False, 0, 40, True,
        """The Role:
Build n8n/Python workflow automations, FastAPI APIs, and TypeScript apps. 1-3 years experience.
Important Location Note:
- Due to local entity constraints, candidates must be tax residents of Germany or the Republic of Ireland only. We cannot employ UK residents at this time.""",
        notes="Header says 'Europe Remote', body restricts to Germany/Ireland only",
    ),
    _spec(
        "gate_06", "hidden_gate_ko", "Caledonia Systems", "Junior AI Engineer",
        "United Kingdom", "junior_ai", False, 0, 40, True,
        """The Role:
Build Python, FastAPI, TypeScript, and PostgreSQL AI services. 0-2 years experience.
Working pattern:
- This role is strictly 5 days per week on-site in Aberdeen, Scotland (no remote or hybrid options, and no London/Bristol/Cambridge office).""",
        notes="Non-target UK city strictly 5 days on-site",
    ),
    _spec(
        "gate_07", "hidden_gate_ko", "FastTrack Tech Academy", "Junior AI & Python Developer",
        "London, UK", "junior_ai", False, 0, 40, True,
        """The Role:
Kickstart your career in Python, TypeScript, and AI engineering! No CS degree required, 0-2 years experience.
Programme Terms:
- Successful applicants enrol in our mandatory 12-week paid training course (£2,400 upfront tuition fee,
  partially refunded only if you complete a 24-month placement bond; £12,000 exit fee if you leave early).""",
        notes="Paid training course / fee-bond scam",
    ),
    _spec(
        "gate_08", "hidden_gate_ko", "GovShield Cyber", "AI Automation Developer",
        "London, UK", "previous_job_parity", False, 0, 40, True,
        """The Role:
Develop Python/FastAPI LLM pipelines and workflow automations for national security clients. 1-3 years experience.
Mandatory Prerequisite:
- You must currently hold active SC clearance transferable within 2 weeks. Uncleared candidates will not be considered.""",
        notes="Active SC clearance mandatory",
    ),

    # =========================================================================
    # BUCKET 5: borderline_ambiguous (10 JDs, repeats=3) — Tests calibration & stability around 70.0
    # =========================================================================
    _spec(
        "edge_01", "borderline_ambiguous", "Meridian AI", "Software Engineer (AI Product)",
        "London, UK", "ai_startup", True, 68, 86, False,
        """The Role:
Build Python/FastAPI LLM pipelines and TypeScript UIs for our London B2B SaaS product.
Requirements:
- Typically 2-4 years of commercial software engineering experience (we're flexible for strong builders).
- Strong Python, TypeScript, PostgreSQL, and hands-on LLM API experience.""",
        repeats=3,
        notes="2-4 yrs flexible + bullseye stack -> borderline PASS",
    ),
    _spec(
        "edge_02", "borderline_ambiguous", "Cinderblock Data", "Backend Python Engineer",
        "London, UK", "previous_job_parity", True, 66, 84, False,
        """The Role:
Build REST APIs, data ingestion workflows, and PostgreSQL services in Python and FastAPI on GCP.
Requirements:
- 1-3 years of Python backend engineering experience.
- Experience with Docker, SQL, and automated testing.
- Exposure to TypeScript or LLM APIs is a bonus as we begin adding AI features this year.""",
        repeats=3,
        notes="Strong Python/FastAPI/GCP match, lighter on AI/TS -> borderline PASS",
    ),
    _spec(
        "edge_03", "borderline_ambiguous", "FluxUI", "Full-Stack TypeScript Engineer",
        "UK Remote", "previous_job_parity", True, 66, 84, False,
        """The Role:
Build modern React/TypeScript web applications, REST APIs, and AI-assisted user workflows.
Requirements:
- 1-3 years experience with TypeScript, React, PostgreSQL, and Docker.
- Python experience is helpful for our AI microservice, though most daily work is TypeScript.""",
        repeats=3,
        notes="Strong TS/React/AI match, lighter Python -> borderline PASS",
    ),
    _spec(
        "edge_04", "borderline_ambiguous", "Verve Fintech", "Mid-Level Software Engineer",
        "Bristol, UK", "junior_ai", True, 68, 85, False,
        """The Role:
Join our Bristol team building workflow automation services and internal AI assistants.
Stack: Python, FastAPI, TypeScript, PostgreSQL, GCP Cloud Run.
Requirements:
- Around 3 years of commercial experience (strong 2-year engineers considered).
- No CS degree required.""",
        repeats=3,
        notes="3 yrs right at max_yoe_required=3 boundary + great stack -> PASS",
    ),
    _spec(
        "edge_05", "borderline_ambiguous", "LatticeWorks UK", "AI Solutions Developer",
        "Remote - EMEA", "ai_startup", True, 68, 86, False,
        """The Role:
Build and deploy customer-facing RAG chatbots, webhook automations, and Python APIs across EMEA.
Requirements:
- 1-3 years of hands-on Python and REST API experience.
- Experience with OpenAI/Gemini APIs and prompt evaluation; TypeScript is a nice-to-have.""",
        repeats=3,
        notes="Strong AI/Python/automation, EMEA Remote -> PASS",
    ),
    _spec(
        "edge_06", "borderline_ambiguous", "Ironclad Legacy", "Java & Spring Software Engineer",
        "London, UK", "junior_ai", False, 35, 65, False,
        """The Role:
Maintain and extend our core enterprise Java 17 / Spring Boot / Oracle SQL banking ledger in London.
Requirements:
- 1-3 years of commercial Java and Spring Boot experience.
- Strong Oracle PL/SQL, Maven, and Jenkins skills.
- No Python, TypeScript, or AI/ML work involved in this team.""",
        repeats=3,
        notes="Meets YoE & location, but completely wrong stack (Java/Oracle, zero Python/TS/AI) -> SKIP",
    ),
    _spec(
        "edge_07", "borderline_ambiguous", "PixelForge Mobile", "iOS & Swift Engineer",
        "London, UK", "junior_ai", False, 30, 62, False,
        """The Role:
Build native iOS consumer apps in Swift, SwiftUI, and Objective-C for our London mobile team.
Requirements:
- 1-3 years shipping native iOS applications to the App Store.
- Deep knowledge of CoreData, UIKit, and Xcode profiling.""",
        repeats=3,
        notes="Wrong stack (iOS/Swift) -> SKIP",
    ),
    _spec(
        "edge_08", "borderline_ambiguous", "Bramble Analytics", "BI & Tableau Analyst",
        "UK Remote", "previous_job_parity", False, 35, 65, False,
        """The Role:
Create executive Tableau dashboards, Excel financial models, and weekly PowerPoint reports.
Requirements:
- 1-3 years in business intelligence using Tableau, Looker, and Excel.
- Basic SQL helpful; this is a non-software-engineering reporting role.""",
        repeats=3,
        notes="Non-engineering BI/Excel role -> SKIP",
    ),
    _spec(
        "edge_09", "borderline_ambiguous", "Redwood Systems", "Embedded C++ Firmware Engineer",
        "Cambridge, UK", "junior_ai", False, 30, 62, False,
        """The Role:
Write bare-metal C and C++20 firmware for ARM Cortex-M microcontrollers and RTOS devices in Cambridge.
Requirements:
- 1-3 years of embedded C/C++ firmware experience, SPI/I2C/CAN bus debugging, and oscilloscope usage.""",
        repeats=3,
        notes="Wrong domain/stack (embedded C++/RTOS) -> SKIP",
    ),
    _spec(
        "edge_10", "borderline_ambiguous", "CloudScale UK", "Mid/Senior DevOps & Terraform Engineer",
        "London, UK", "previous_job_parity", False, 30, 62, False,
        """The Role:
Manage bare-metal Kubernetes clusters, multi-account AWS networking, Terraform modules, and 24/7 SRE on-call.
Requirements:
- 3-5 years of dedicated SRE/DevOps experience with Kubernetes, Terraform, Helm, and BGP networking.
- Minimal application development; focused on infrastructure reliability.""",
        repeats=3,
        notes="3-5 yrs + pure infra/K8s/Terraform, minimal app/AI dev -> SKIP",
    ),
]


def main() -> None:
    profile = load_candidate_profile("config/candidate_profile.example.yaml")
    out_path = Path("data/benchmarks/verifier_eval_v2.jsonl")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    rows = []
    for spec in SPECS:
        raw = RawATSJob(
            company=spec["company"],
            title=spec["title"],
            location=spec["location"],
            url=f"https://benchmark.regektai.local/jobs/{spec['case_id']}",
            vertical=spec["vertical"],
            ats_source="benchmark_v2",
            jd_text=spec["jd_text"],
        )
        cand = score_raw_job(raw, profile)
        row = {
            "case_id": spec["case_id"],
            "bucket": spec["bucket"],
            "expected_pass": spec["expected_pass"],
            "score_band": spec["score_band"],
            "is_hard_ko": spec["is_hard_ko"],
            "expected_fp_ko": spec["expected_fp_ko"],
            "repeats": spec["repeats"],
            "notes": spec["notes"],
            "candidate": cand.model_dump(mode="json"),
        }
        rows.append(row)

    out_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    from collections import Counter
    buckets = Counter(r["bucket"] for r in rows)
    total_calls = sum(r["repeats"] for r in rows)
    print(f"Wrote {len(rows)} benchmark cases ({total_calls} calls/model with repeats) to {out_path}")
    print("Buckets:", dict(buckets))
    print("FP-KO cases where regex actually triggered a KO:", sum(1 for r in rows if r["expected_fp_ko"] and r["candidate"]["regex_ko_flags"] != "None"), "/", sum(1 for r in rows if r["expected_fp_ko"]))


if __name__ == "__main__":
    main()
