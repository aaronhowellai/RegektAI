"""Stage 0: Fail-Safe Gmail Auto-Triage Policy Engine."""

from __future__ import annotations

import re
from enum import Enum
from pydantic import BaseModel, Field

from regektai.config import GmailTriageConfig


class EmailCategory(str, Enum):
    CONFIRMATION = "confirmation"
    HOLDING_UPDATE = "holding_update"
    REJECTION = "rejection"
    SCREENING = "screening"
    OA_1 = "oa_1"
    OA_2 = "oa_2"
    HUMAN_FOLLOWUP = "human_followup"
    OFFER = "offer"
    NON_JOB = "non_job"


CRITICAL_CATEGORIES = {
    EmailCategory.SCREENING,
    EmailCategory.OA_1,
    EmailCategory.OA_2,
    EmailCategory.HUMAN_FOLLOWUP,
    EmailCategory.OFFER,
}

CATEGORY_TO_GMAIL_LABEL: dict[EmailCategory, str | None] = {
    EmailCategory.CONFIRMATION: "Confirmation",
    EmailCategory.HOLDING_UPDATE: "Follow-up (1)",
    EmailCategory.REJECTION: "🔴",
    EmailCategory.SCREENING: "Screening",
    EmailCategory.OA_1: "OA 1",
    EmailCategory.OA_2: "OA 2",
    EmailCategory.HUMAN_FOLLOWUP: "Follow-up (1)",
    EmailCategory.OFFER: "🟢",
    EmailCategory.NON_JOB: None,
}


class EmailTriageResult(BaseModel):
    message_id: str
    company_name: str = ""
    subject: str
    category: EmailCategory
    is_action_required: bool = True
    confidence: float = Field(ge=0.0, le=1.0)
    summary: str = ""


class TriageAction(BaseModel):
    message_id: str
    company_name: str
    subject: str
    label_to_add: str | None
    mark_as_read: bool
    star_message: bool
    sync_to_applied_companies: bool
    reason: str


def decide_triage_action(result: EmailTriageResult, cfg: GmailTriageConfig) -> TriageAction:
    """
    Fail-safe decision function:
    NEVER marks an email as read if:
      - is_action_required is True
      - category is critical (Screening / OA / Offer / Human Follow-up)
      - confidence < cfg.min_confidence_to_mark_read
    """
    label = CATEGORY_TO_GMAIL_LABEL.get(result.category)
    is_critical = result.category in CRITICAL_CATEGORIES or result.is_action_required
    low_confidence = result.confidence < cfg.min_confidence_to_mark_read

    mark_read = False
    if not is_critical and not low_confidence:
        if result.category == EmailCategory.CONFIRMATION and cfg.mark_confirmations_read:
            mark_read = True
        elif result.category == EmailCategory.HOLDING_UPDATE and cfg.mark_holding_updates_read:
            mark_read = True
        elif result.category == EmailCategory.REJECTION and cfg.mark_rejections_read:
            mark_read = True

    star = is_critical and result.category != EmailCategory.NON_JOB
    sync_applied = result.category != EmailCategory.NON_JOB and bool(result.company_name.strip())

    if is_critical:
        reason = f"CRITICAL ({result.category.value}): keep UNREAD + Star."
    elif low_confidence:
        reason = f"Low confidence ({result.confidence:.2f} < {cfg.min_confidence_to_mark_read:.2f}): fail-safe keep UNREAD."
    elif mark_read:
        reason = f"Routine ({result.category.value}, conf={result.confidence:.2f}): label & mark read."
    else:
        reason = f"Routine ({result.category.value}): label only (configured keep unread)."

    return TriageAction(
        message_id=result.message_id,
        company_name=result.company_name,
        subject=result.subject,
        label_to_add=label,
        mark_as_read=mark_read,
        star_message=star,
        sync_to_applied_companies=sync_applied,
        reason=reason,
    )


ATS_DOMAINS = (
    "ashbyhq.com",
    "greenhouse-mail.io",
    "greenhouse.io",
    "hire.lever.co",
    "lever.co",
    "workablemail.com",
    "teamtailor-mail.com",
    "myworkday.com",
    "cvmail.net",
    "smartrecruiters.com",
    "icims.com",
    "hrpanda.co",
    "oraclecloud.com",
    "workflow.mail.us2.cloud.oracle.com",
)


def _extract_company_name(sender: str, subject: str) -> str:
    """Extract a clean company name from ATS sender headers or subject lines."""
    display = re.sub(r"\s*<.*?>", "", sender).strip().strip('"').strip("'")
    # Handle Teamtailor style: "Ricky Patel - Blue Light Card" -> "Blue Light Card"
    if " - " in display:
        display = display.split(" - ")[-1].strip()
    # Strip generic recruiting suffixes
    display = re.sub(
        r"\b(hiring team|talent team|talent acquisition|recruitment|human resources|careers|team|p&o)\b",
        "",
        display,
        flags=re.IGNORECASE,
    ).strip(" -|:,")

    generic_senders = {"", "workable", "recruitment", "no-reply", "noreply", "donotreply", "archer"}
    if display.lower() in generic_senders or "@" in display:
        m = re.search(
            r"(?:applying to|application to|interest in|thank you from|at)\s+([A-Za-z0-9.&:'\- ]{2,45}?)(?:[!,\-–—|]|$)",
            subject,
            flags=re.IGNORECASE,
        )
        if m:
            return m.group(1).strip()
        # Workday fallback: DoNotReply.Barings@myworkday.com -> Barings
        m_wd = re.search(r"donotreply\.([a-z0-9\-]+)@", sender, flags=re.IGNORECASE)
        if m_wd:
            return m_wd.group(1).strip()
    return display or sender.strip()


def _is_job_related(sender: str, subject: str, body: str) -> bool:
    """Return True if the message is plausibly job/recruiting related."""
    s_low = sender.lower()
    if any(dom in s_low for dom in ATS_DOMAINS):
        return True
    blob = f"{sender}\n{subject}\n{body[:1000]}".lower()
    return bool(
        re.search(
            r"\b(application|applying|interview|candidate|recruiter|talent|hiring|career|role|position|assessment|hackerrank|codility|calendly|intro chat|offer)\b",
            blob,
        )
    )


def heuristic_classify_email(message_id: str, sender: str, subject: str, body: str) -> EmailTriageResult:
    """Fast deterministic baseline classifier used in offline/dry-run mode or pre-LLM."""
    if not _is_job_related(sender, subject, body):
        return EmailTriageResult(
            message_id=message_id,
            company_name="",
            subject=subject,
            category=EmailCategory.NON_JOB,
            is_action_required=False,
            confidence=0.95,
            summary="Non-job email - leave completely untouched.",
        )

    blob = f"{subject}\n{body[:1500]}".lower()
    company = _extract_company_name(sender, subject)

    if re.search(r"\b(hackerrank|codility|codesignal|online\s+assessment|coding\s+challenge|take-home)\b", blob):
        return EmailTriageResult(
            message_id=message_id, company_name=company, subject=subject,
            category=EmailCategory.OA_1, is_action_required=True, confidence=0.92,
            summary="Online assessment / coding challenge invite.",
        )
    if re.search(r"\b(interview|schedule\s+a\s+call|calendly|intro\s+chat|like\s+to\s+speak|whatsapp)\b", blob):
        return EmailTriageResult(
            message_id=message_id, company_name=company, subject=subject,
            category=EmailCategory.SCREENING, is_action_required=True, confidence=0.90,
            summary="Interview or screening call invitation.",
        )
    if re.search(r"\b(regret\s+to\s+inform|not\s+selected|move\s+forward\s+with\s+other\s+candidates|unfortunately)\b", blob):
        return EmailTriageResult(
            message_id=message_id, company_name=company, subject=subject,
            category=EmailCategory.REJECTION, is_action_required=False, confidence=0.93,
            summary="Automated rejection.",
        )
    if re.search(r"\b(still\s+being\s+considered|taking\s+a\s+little\s+longer|still\s+reviewing)\b", blob):
        return EmailTriageResult(
            message_id=message_id, company_name=company, subject=subject,
            category=EmailCategory.HOLDING_UPDATE, is_action_required=False, confidence=0.90,
            summary="Holding update (still under review).",
        )
    if re.search(
        r"\b(thanks?\s+for\s+applying|thank\s+you\s+for\s+applying|thank\s+you\s+for\s+your\s+interest|"
        r"thanks\s+for\s+your\s+(?:job\s+)?application|received\s+your\s+(?:job\s+)?application|"
        r"we\s+have\s+your\s+application|application\s+received|application\s+sent\s+via|self-identification\s+survey)\b",
        blob,
    ):
        return EmailTriageResult(
            message_id=message_id, company_name=company, subject=subject,
            category=EmailCategory.CONFIRMATION, is_action_required=False, confidence=0.95,
            summary="Routine application confirmation.",
        )
    return EmailTriageResult(
        message_id=message_id, company_name=company, subject=subject,
        category=EmailCategory.HUMAN_FOLLOWUP, is_action_required=True, confidence=0.60,
        summary="Unclassified job email - fail-safe keep unread.",
    )
