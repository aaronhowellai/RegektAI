"""Stage 3 (Tier 1 + Tier 2): ATS Form, Screening Question & Hydration Extractor.

Zero-browser, API-first extraction pipeline:
- Tier 1: Deterministic public APIs (Ashby GraphQL, Greenhouse ?questions=true,
  Workable v2, Lever /apply, Hacker News Firebase API).
- Tier 2: Lightweight HTTP GET with standard browser User-Agent extracting
  embedded ATS iframes, SSR <form> fields, mailto: links, and framework
  hydration JSON (__NEXT_DATA__, __NUXT__, __remixContext, AF_initDataCallback).
"""

from __future__ import annotations

import html
import json
import re
import urllib.parse
from html.parser import HTMLParser
from typing import Any, Literal

from pydantic import BaseModel, Field

from regektai.http_transport import HttpTransport, redact_url_secrets
from regektai.models import is_valid_https_url

_STRICT_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_STRICT_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

BLOCKED_HOSTS = (
    "myworkdayjobs.com",
    "icims.com",
    "taleo.net",
    "successfactors.com",
    "brassring.com",
)

WAF_OR_CLOSED_MARKERS = (
    "cf-turnstile",
    "challenge-platform",
    "attention required! | cloudflare",
    "verify you are human",
    "enable javascript and cookies to continue",
    "no longer accepting applications",
    "this job is no longer available",
    "position has been filled",
)

# Boilerplate fields that do not warrant a screening-question prep doc on their own
BOILERPLATE_PATTERNS = (
    r"^(?:full\s+)?name$",
    r"^(?:first|last|legal|preferred)\s+name$",
    r"^e-?mail(?:\s+address)?$",
    r"^(?:phone|mobile|telephone)(?:\s+number)?$",
    r"^(?:resume|cv|curriculum\s+vitae)(?:\s*/\s*(?:cv|resume))?$",
    r"^linkedin(?:\s+(?:profile|url))?$",
    r"^github(?:\s+(?:profile|url))?$",
    r"^(?:website|portfolio|personal\s+site|other\s+website)(?:\s+url)?$",
    r"^(?:current\s+)?(?:location|city|address|country)$",
    r"^pronouns?$",
    r"^(?:gender|race|ethnicity|veteran|disability|hispanic|latino|sexual\s+orientation|eeo|equal\s+opportunity)",
    r"^how\s+did\s+you\s+hear\s+about\s+us",
    r"^privacy\s+(?:policy|notice|consent)",
    r"^(?:gdpr|data\s+privacy|consent)",
)

ExtractionStatus = Literal["ok", "no_questions", "non_standard", "blocked", "error"]


class FormField(BaseModel):
    label: str
    field_type: str = "text"
    required: bool = False
    options: list[str] = Field(default_factory=list)
    description: str = ""
    is_boilerplate: bool = False


class ExtractedForm(BaseModel):
    url: str
    platform: str
    tier: Literal["tier1_api", "tier2_http", "blocked"]
    status: ExtractionStatus
    apply_method: Literal["ats_form", "email", "hn_comment", "external_link", "blocked"] = "ats_form"
    fields: list[FormField] = Field(default_factory=list)
    mailto_links: list[str] = Field(default_factory=list)
    raw_context: str = ""
    hydration_hints: list[str] = Field(default_factory=list)
    note: str = ""

    @property
    def screening_fields(self) -> list[FormField]:
        return [f for f in self.fields if not f.is_boilerplate]


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    text = re.sub(r"</p\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"[ \t]+", " ", text).strip()


def is_boilerplate_label(label: str) -> bool:
    cleaned = re.sub(r"[^a-z0-9\s/+-]", "", label.lower()).strip()
    if not cleaned:
        return True
    return any(re.search(pat, cleaned) for pat in BOILERPLATE_PATTERNS)


def _http_get(
    url: str,
    *,
    timeout: int = 12,
    headers: dict[str, str] | None = None,
    transport: HttpTransport | None = None,
) -> tuple[int, str]:
    req_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "text/html,application/json,*/*"}
    if headers:
        req_headers.update(headers)
    if transport is not None:
        resp = transport.get(url, headers=req_headers, timeout=float(timeout), raise_for_status=False)
    else:
        with HttpTransport() as client:
            resp = client.get(url, headers=req_headers, timeout=float(timeout), raise_for_status=False)
    return int(resp.status_code), resp.text


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout: int = 12,
    transport: HttpTransport | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if transport is not None:
        resp = transport.post(
            url,
            headers=headers,
            json_body=payload,
            timeout=float(timeout),
            expected_kind="json",
            raise_for_status=False,
        )
    else:
        with HttpTransport() as client:
            resp = client.post(
                url,
                headers=headers,
                json_body=payload,
                timeout=float(timeout),
                expected_kind="json",
                raise_for_status=False,
            )
    if resp.status_code >= 400:
        return int(resp.status_code), {}
    data = resp.json()
    return int(resp.status_code), data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# Tier 1: Deterministic ATS API Extractors
# ---------------------------------------------------------------------------


def _extract_ashby(
    org: str,
    posting_id: str,
    url: str,
    timeout: int,
    *,
    transport: HttpTransport | None = None,
) -> ExtractedForm:
    query = """
    query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) {
      jobPosting(
        organizationHostedJobsPageName: $organizationHostedJobsPageName
        jobPostingId: $jobPostingId
      ) {
        id
        title
        applicationForm {
          sections {
            title
            fieldEntries {
              isRequired
              descriptionHtml
              field
            }
          }
        }
      }
    }
    """
    graphql_payload = {
        "operationName": "ApiJobPosting",
        "variables": {
            "organizationHostedJobsPageName": org,
            "jobPostingId": posting_id,
        },
        "query": query,
    }
    graphql_url = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting"
    if transport is not None:
        status_code, data = _http_post_json(graphql_url, graphql_payload, timeout=timeout, transport=transport)
    else:
        status_code, data = _http_post_json(graphql_url, graphql_payload, timeout=timeout)
    if status_code >= 400 or not data:
        return ExtractedForm(
            url=url,
            platform="ashby",
            tier="tier1_api",
            status="error",
            note=f"Ashby GraphQL returned HTTP {status_code}",
        )

    posting = (data.get("data") or {}).get("jobPosting")
    if not posting:
        return ExtractedForm(
            url=url,
            platform="ashby",
            tier="tier1_api",
            status="blocked",
            apply_method="blocked",
            note="Ashby posting not found or closed",
        )

    fields: list[FormField] = []
    sections = ((posting.get("applicationForm") or {}).get("sections")) or []
    for sec in sections:
        for entry in sec.get("fieldEntries") or []:
            field_obj = entry.get("field") or {}
            label = str(field_obj.get("title") or field_obj.get("path") or "").strip()
            if not label:
                continue
            ftype = str(field_obj.get("type") or "text")
            options = [
                str(opt.get("label") or opt.get("value") or "").strip()
                for opt in (field_obj.get("selectableValues") or [])
                if opt
            ]
            desc = strip_html(str(entry.get("descriptionHtml") or ""))
            fields.append(
                FormField(
                    label=label,
                    field_type=ftype,
                    required=bool(entry.get("isRequired")),
                    options=[o for o in options if o],
                    description=desc,
                    is_boilerplate=is_boilerplate_label(label),
                )
            )

    has_real = any(not f.is_boilerplate for f in fields)
    return ExtractedForm(
        url=url,
        platform="ashby",
        tier="tier1_api",
        status="ok" if has_real else "no_questions",
        apply_method="ats_form",
        fields=fields,
    )


def _extract_greenhouse(
    org: str,
    job_id: str,
    url: str,
    timeout: int,
    *,
    transport: HttpTransport | None = None,
) -> ExtractedForm:
    encoded_org = urllib.parse.quote(org, safe="")
    encoded_job_id = urllib.parse.quote(job_id, safe="")
    api_url = f"https://boards-api.greenhouse.io/v1/boards/{encoded_org}/jobs/{encoded_job_id}?questions=true"
    if transport is not None:
        status_code, body = _http_get(api_url, timeout=timeout, transport=transport)
    else:
        status_code, body = _http_get(api_url, timeout=timeout)
    if status_code == 404:
        return ExtractedForm(
            url=url,
            platform="greenhouse",
            tier="tier1_api",
            status="blocked",
            apply_method="blocked",
            note="Greenhouse job returned 404 (likely closed)",
        )
    if status_code >= 400:
        return ExtractedForm(
            url=url,
            platform="greenhouse",
            tier="tier1_api",
            status="error",
            note=f"Greenhouse API returned HTTP {status_code}",
        )

    data = json.loads(body)
    fields: list[FormField] = []
    for q in data.get("questions") or []:
        label = str(q.get("label") or "").strip()
        if not label:
            continue
        subfields = q.get("fields") or []
        ftype = str(subfields[0].get("type") or "text") if subfields else "text"
        options = [
            str(v.get("label") or "").strip()
            for sf in subfields
            for v in (sf.get("values") or [])
            if v
        ]
        desc = strip_html(str(q.get("description") or ""))
        fields.append(
            FormField(
                label=label,
                field_type=ftype,
                required=bool(q.get("required")),
                options=[o for o in options if o],
                description=desc,
                is_boilerplate=is_boilerplate_label(label),
            )
        )

    has_real = any(not f.is_boilerplate for f in fields)
    return ExtractedForm(
        url=url,
        platform="greenhouse",
        tier="tier1_api",
        status="ok" if has_real else "no_questions",
        apply_method="ats_form",
        fields=fields,
    )


def _extract_workable(
    org: str,
    shortcode: str,
    url: str,
    timeout: int,
    *,
    transport: HttpTransport | None = None,
) -> ExtractedForm:
    encoded_org = urllib.parse.quote(org, safe="")
    encoded_shortcode = urllib.parse.quote(shortcode, safe="")
    api_url = f"https://apply.workable.com/api/v2/accounts/{encoded_org}/jobs/{encoded_shortcode}/form"
    if transport is not None:
        status_code, body = _http_get(api_url, timeout=timeout, transport=transport)
    else:
        status_code, body = _http_get(api_url, timeout=timeout)
    if status_code >= 400:
        return ExtractedForm(
            url=url,
            platform="workable",
            tier="tier1_api",
            status="error",
            note=f"Workable form API returned HTTP {status_code}",
        )
    data = json.loads(body)
    fields: list[FormField] = []
    for q in data.get("questions") or []:
        label = str(q.get("body") or q.get("label") or "").strip()
        if not label:
            continue
        options = [str(c.get("body") or "").strip() for c in (q.get("choices") or []) if c]
        fields.append(
            FormField(
                label=label,
                field_type=str(q.get("type") or "text"),
                required=bool(q.get("required")),
                options=[o for o in options if o],
                is_boilerplate=is_boilerplate_label(label),
            )
        )
    has_real = any(not f.is_boilerplate for f in fields)
    return ExtractedForm(
        url=url,
        platform="workable",
        tier="tier1_api",
        status="ok" if has_real else "no_questions",
        apply_method="ats_form",
        fields=fields,
    )


def _extract_hackernews(
    item_id: str,
    url: str,
    timeout: int,
    *,
    transport: HttpTransport | None = None,
) -> ExtractedForm:
    api_url = f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json"
    if transport is not None:
        status_code, body = _http_get(api_url, timeout=timeout, transport=transport)
    else:
        status_code, body = _http_get(api_url, timeout=timeout)
    if status_code >= 400 or not body:
        return ExtractedForm(
            url=url,
            platform="hackernews",
            tier="tier1_api",
            status="error",
            note=f"HN Firebase API returned HTTP {status_code}",
        )
    data = json.loads(body) or {}
    text = strip_html(str(data.get("text") or ""))
    emails = sorted(set(re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)))
    apply_method: Literal["email", "hn_comment"] = "email" if emails else "hn_comment"
    return ExtractedForm(
        url=url,
        platform="hackernews",
        tier="tier1_api",
        status="non_standard",
        apply_method=apply_method,
        mailto_links=emails,
        raw_context=text[:3000],
        note="Hacker News posting: if replying on HN, output human-rewrite talking points only (HN bans AI-generated comments).",
    )


# ---------------------------------------------------------------------------
# Tier 2: Lightweight HTTP Hydration + Form Extractor (Zero Chrome)
# ---------------------------------------------------------------------------


class _SimpleFormParser(HTMLParser):
    """Stdlib HTML parser extracting forms, labels, inputs, iframes, and mailto links."""

    def __init__(self) -> None:
        super().__init__()
        self.iframes: list[str] = []
        self.mailto_links: list[str] = []
        self.apply_links: list[str] = []
        self.labels_by_for: dict[str, str] = {}
        self.inputs: list[dict[str, Any]] = []
        self._in_label = False
        self._label_for: str | None = None
        self._label_buf: list[str] = []
        self._in_select = False
        self._select_options: list[str] = []
        self._in_option = False
        self._option_buf: list[str] = []
        self._current_select: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "iframe" and attr_map.get("src"):
            self.iframes.append(attr_map["src"])
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href.lower().startswith("mailto:"):
                addr = href[7:].split("?")[0].strip()
                if addr and _STRICT_EMAIL_RE.fullmatch(addr):
                    self.mailto_links.append(addr)
            elif any(tok in href.lower() for tok in ("/apply", "#apply", "application")):
                self.apply_links.append(href)
        elif t == "label":
            self._in_label = True
            self._label_for = attr_map.get("for") or None
            self._label_buf = []
        elif t in ("input", "textarea"):
            itype = attr_map.get("type", "textarea" if t == "textarea" else "text").lower()
            if itype in ("hidden", "submit", "button", "reset", "image"):
                return
            self.inputs.append(
                {
                    "id": attr_map.get("id", ""),
                    "name": attr_map.get("name", ""),
                    "type": itype,
                    "placeholder": attr_map.get("placeholder", ""),
                    "aria_label": attr_map.get("aria-label", ""),
                    "required": "required" in attr_map or attr_map.get("aria-required") == "true",
                    "options": [],
                }
            )
        elif t == "select":
            self._in_select = True
            self._select_options = []
            self._current_select = {
                "id": attr_map.get("id", ""),
                "name": attr_map.get("name", ""),
                "type": "select",
                "placeholder": "",
                "aria_label": attr_map.get("aria-label", ""),
                "required": "required" in attr_map or attr_map.get("aria-required") == "true",
                "options": [],
            }
        elif t == "option" and self._in_select:
            self._in_option = True
            self._option_buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "label" and self._in_label:
            text = re.sub(r"\s+", " ", "".join(self._label_buf)).strip()
            if self._label_for and text:
                self.labels_by_for[self._label_for] = text
            self._in_label = False
            self._label_for = None
        elif t == "option" and self._in_option:
            opt = re.sub(r"\s+", " ", "".join(self._option_buf)).strip()
            if opt:
                self._select_options.append(opt)
            self._in_option = False
        elif t == "select" and self._in_select:
            if self._current_select is not None:
                self._current_select["options"] = self._select_options
                self.inputs.append(self._current_select)
            self._in_select = False
            self._current_select = None

    def handle_data(self, data: str) -> None:
        if self._in_label:
            self._label_buf.append(data)
        if self._in_option:
            self._option_buf.append(data)


def _extract_hydration_hints(html_body: str) -> list[str]:
    """Detect SSR hydration payloads (Next.js, Nuxt, Remix, Google Wiz, JSON-LD)."""
    hints: list[str] = []
    patterns = (
        ("next_data", r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>'),
        ("nuxt", r"window\.__NUXT__\s*=\s*(\{.*?\});"),
        ("remix", r"window\.__remixContext\s*=\s*(\{.*?\});"),
        ("google_wiz", r"AF_initDataCallback\(\{key:\s*'[^']+',.*?data:(.*?),\s*sideChannel:"),
        ("json_ld", r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>'),
    )
    for name, pat in patterns:
        for m in re.finditer(pat, html_body, flags=re.S | re.IGNORECASE):
            snippet = m.group(1).strip()
            if snippet:
                hints.append(f"[{name}] {snippet[:1200]}")
                break
    return hints


def _match_tier1_url(url: str) -> tuple[str, tuple[str, ...]] | None:
    if not is_valid_https_url(url):
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    path = parsed.path or ""

    # Ashby: https://jobs.ashbyhq.com/<org>/<uuid>[/application]
    if host == "jobs.ashbyhq.com":
        m = re.fullmatch(r"/([^/]+)/([0-9a-fA-F-]{8,})(?:/application)?/?", path)
        if m and _STRICT_SLUG_RE.fullmatch(m.group(1)) and m.group(1) not in (".", ".."):
            return "ashby", (m.group(1), m.group(2))
        return None

    # Greenhouse: https://(job-boards|boards).greenhouse.io/<org>/jobs/<id>
    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io"):
        m = re.fullmatch(r"/([^/]+)/jobs/(\d+)/?", path)
        if m and _STRICT_SLUG_RE.fullmatch(m.group(1)) and m.group(1) not in (".", ".."):
            return "greenhouse", (m.group(1), m.group(2))
        return None

    # Workable: https://apply.workable.com/<org>/j/<shortcode>
    if host == "apply.workable.com":
        m = re.fullmatch(r"/([^/]+)/j/([A-Za-z0-9]+)/?", path)
        if m and _STRICT_SLUG_RE.fullmatch(m.group(1)) and m.group(1) not in (".", ".."):
            return "workable", (m.group(1), m.group(2))
        return None

    # Hacker News: https://news.ycombinator.com/item?id=<id>
    if host == "news.ycombinator.com" and path == "/item":
        qs = urllib.parse.parse_qs(parsed.query)
        item_ids = qs.get("id") or []
        if item_ids and re.fullmatch(r"\d+", item_ids[0]):
            return "hackernews", (item_ids[0],)
        return None

    return None


def extract_application_form(
    url: str,
    *,
    timeout: int = 12,
    _depth: int = 0,
    transport: HttpTransport | None = None,
) -> ExtractedForm:
    """Extract screening questions or apply metadata for a job URL (Tier 1 API -> Tier 2 HTTP)."""
    if not is_valid_https_url(url):
        return ExtractedForm(
            url=redact_url_secrets(str(url or "")),
            platform="invalid",
            tier="blocked",
            status="blocked",
            apply_method="blocked",
            note="Disallowed or malformed non-HTTPS job URL.",
        )

    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")

    if any(host == b or host.endswith(f".{b}") for b in BLOCKED_HOSTS):
        return ExtractedForm(
            url=url,
            platform=host,
            tier="blocked",
            status="blocked",
            apply_method="blocked",
            note="Auth-gated enterprise ATS portal; requires manual application.",
        )

    # Tier 1: Direct public ATS APIs
    t1 = _match_tier1_url(url)
    if t1:
        platform, args = t1
        try:
            if platform == "ashby":
                return _extract_ashby(args[0], args[1], url, timeout, transport=transport)
            if platform == "greenhouse":
                return _extract_greenhouse(args[0], args[1], url, timeout, transport=transport)
            if platform == "workable":
                return _extract_workable(args[0], args[1], url, timeout, transport=transport)
            if platform == "hackernews":
                return _extract_hackernews(args[0], url, timeout, transport=transport)
        except Exception as exc:  # noqa: BLE001
            return ExtractedForm(
                url=url,
                platform=platform,
                tier="tier1_api",
                status="error",
                note=f"Tier 1 {platform} extractor error: {redact_url_secrets(str(exc))}",
            )

    # Lever uses an SSR /apply page that Tier 2 parses cleanly
    fetch_url = url
    if host == "jobs.lever.co" and not parsed.path.rstrip("/").endswith("/apply"):
        fetch_url = url.rstrip("/") + "/apply"

    # Tier 2: Lightweight HTTP GET + SSR/Hydration + DOM Form Extractor
    try:
        if transport is not None:
            status_code, html_body = _http_get(fetch_url, timeout=timeout, transport=transport)
        else:
            status_code, html_body = _http_get(fetch_url, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return ExtractedForm(
            url=url,
            platform=host or "web",
            tier="tier2_http",
            status="error",
            note=f"HTTP fetch failed: {redact_url_secrets(str(exc))}",
        )

    if status_code in (401, 403, 404, 410):
        return ExtractedForm(
            url=url,
            platform=host or "web",
            tier="blocked",
            status="blocked",
            apply_method="blocked",
            note=f"HTTP {status_code} (login-gated, WAF-blocked, or closed posting).",
        )

    lower_body = html_body.lower()
    if any(marker in lower_body for marker in WAF_OR_CLOSED_MARKERS):
        return ExtractedForm(
            url=url,
            platform=host or "web",
            tier="blocked",
            status="blocked",
            apply_method="blocked",
            note="Detected anti-bot challenge or closed job notice.",
        )

    parser = _SimpleFormParser()
    parser.feed(html_body)

    # Check if an embedded ATS iframe points straight to a Tier 1 API
    if _depth < 1:
        for iframe_src in parser.iframes:
            abs_iframe = urllib.parse.urljoin(fetch_url, iframe_src)
            if is_valid_https_url(abs_iframe) and _match_tier1_url(abs_iframe):
                delegated = extract_application_form(
                    abs_iframe, timeout=timeout, _depth=_depth + 1, transport=transport
                )
                delegated.note = (
                    f"Extracted via embedded iframe ({redact_url_secrets(abs_iframe)}). {delegated.note}"
                ).strip()
                return delegated

    fields: list[FormField] = []
    seen_labels: set[str] = set()
    for inp in parser.inputs:
        label = (
            parser.labels_by_for.get(inp["id"], "")
            or inp["aria_label"]
            or inp["placeholder"]
            or inp["name"]
        ).strip()
        if not label or label.lower() in seen_labels:
            continue
        seen_labels.add(label.lower())
        fields.append(
            FormField(
                label=label,
                field_type=inp["type"],
                required=bool(inp["required"]),
                options=inp["options"],
                is_boilerplate=is_boilerplate_label(label),
            )
        )

    mailto_links = sorted(set(parser.mailto_links))
    hydration_hints = _extract_hydration_hints(html_body)
    plain_snippet = strip_html(html_body)[:2500]

    if fields:
        has_real = any(not f.is_boilerplate for f in fields)
        return ExtractedForm(
            url=url,
            platform="lever" if "jobs.lever.co" in host else (host or "web"),
            tier="tier2_http",
            status="ok" if has_real else "no_questions",
            apply_method="ats_form",
            fields=fields,
            mailto_links=mailto_links,
            hydration_hints=hydration_hints,
        )

    if mailto_links:
        return ExtractedForm(
            url=url,
            platform=host or "web",
            tier="tier2_http",
            status="non_standard",
            apply_method="email",
            mailto_links=mailto_links,
            raw_context=plain_snippet,
            hydration_hints=hydration_hints,
            note="No HTML form detected; direct email apply link found.",
        )

    # Empty CSR-only SPA shell detection (no forms, no mailto, minimal text)
    if len(plain_snippet) < 250 and not hydration_hints:
        return ExtractedForm(
            url=url,
            platform=host or "web",
            tier="blocked",
            status="blocked",
            apply_method="blocked",
            note="Client-side JS SPA shell without SSR form markup; requires manual application.",
        )

    return ExtractedForm(
        url=url,
        platform=host or "web",
        tier="tier2_http",
        status="non_standard" if hydration_hints else "no_questions",
        apply_method="external_link",
        raw_context=plain_snippet,
        hydration_hints=hydration_hints,
        note="No static HTML form fields found; handed context/hydration hints to Tier 3 reasoning gate.",
    )
