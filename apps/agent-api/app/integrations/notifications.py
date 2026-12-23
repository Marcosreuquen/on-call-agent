"""Prepare bounded completion messages for a configured destination."""
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.domain.incidents import Status
from app.observability.redaction import redact


@dataclass(frozen=True)
class Delivery:
    status: str
    reason: str | None = None
    http_status: int | None = None
    retry_after: int = 0


def _line(value, limit):
    return " ".join(redact(str(value or "")).split())[:limit]


def completion_message(job, result, repo):
    if job.mode != "connected" or result.get("status") != Status.READY:
        return None
    proposal = result.get("proposal") or {}
    publication = proposal.get("publication") or {}
    url = publication.get("url")
    if publication.get("draft") is not True or not isinstance(url, str) or not repo:
        return None
    status = publication.get("status")
    if status not in {"draft_opened", "draft_with_pending_review_metadata", "existing_pr"}:
        return None
    if status == "existing_pr" and publication.get("state") != "open":
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if ((parsed.scheme, parsed.netloc) != ("https", "github.com") or parsed.query or parsed.fragment
            or not re.fullmatch(rf"/{re.escape(repo)}/pull/[1-9][0-9]*", parsed.path, re.IGNORECASE)):
        return None
    return {
        "incident_id": job.identifier,
        "alert_id": job.alert.alert_id,
        "service": job.alert.service,
        "severity": job.alert.severity,
        "alert": _line(job.alert.summary, 300),
        "fix": _line(proposal.get("summary") or proposal.get("title"), 400),
        "pr_url": url,
    }
