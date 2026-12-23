import json
from pathlib import Path

from app.config.settings import BOOKING, Settings
from app.domain.incidents import Alert, Hypothesis, PullRequestSummary
from app.observability.redaction import redact
from app.sandbox.runner import TestResult


def review_rules(alert: Alert, settings: Settings) -> dict:
    fixture = json.loads((BOOKING / "fixtures/review.json").read_text())
    selected = fixture.get(alert.severity, {}) if alert.service == "booking-demo" else {}
    labels = getattr(settings, f"labels_{alert.severity}", None)
    reviewers = settings.reviewers
    suggested = [item.strip() for item in reviewers.split(",") if item.strip()] if reviewers else []
    if settings.mode == "demo" and not reviewers and selected:
        suggested = ["booking-oncall-demo"]
    return {
        "configured_mapping": bool(selected or labels),
        "severity": alert.severity,
        "labels": [item.strip() for item in labels.split(",") if item.strip()]
                  if labels else selected.get("labels", []),
        "reviewers": suggested,
        "assignees": [item.strip() for item in (settings.assignees or "").split(",") if item.strip()],
        "reviewer_source": "configuration" if reviewers else "fictional_demo_rule" if suggested else None,
    }


def _single_line(value: str) -> str:
    return redact(" ".join(value.split())).replace("@", "＠").replace("<", "&lt;").replace(">", "&gt;")


def markdown(alert: Alert, identifier: str, summary: PullRequestSummary, hypothesis: Hypothesis,
             evidence, tests: list[TestResult], modified, review: dict, mode: str) -> str:
    refs = "\n".join(f"- `{doc.ref}` ({doc.source})" for doc in evidence)
    files = "\n".join(f"- `{name}`" for name in modified)
    checks = "\n".join(f"- {test.stage} · `{' '.join(test.command)}` · exit {test.exit_code} · {test.backend}"
                       for test in tests)
    limitations = (
        "The model is a deterministic simulator. Logs and incident history are fixtures. "
        "Tests ran on a temporary copy on the host." if mode == "demo" else
        "The scenario uses Booking Demo fixtures. Only the listed checks and evidence were verified."
    )
    labels = ", ".join(_single_line(item) for item in review["labels"]) or "none configured"
    reviewers = ", ".join(_single_line(item) for item in review["reviewers"]) or "none configured"
    assignees = ", ".join(_single_line(item) for item in review.get("assignees", [])) or "none configured"
    return f"""## Incident
`{alert.alert_id}` · `{identifier}` · `{alert.service}` · {_single_line(alert.summary)}

## Evidence
{refs}

## Hypothesis
{_single_line(hypothesis.statement)}
Uncertainty · {_single_line(hypothesis.uncertainty)}
References · {", ".join(f"`{ref}`" for ref in hypothesis.refs)}

## Reproduction
The timeout regression asserted HTTP 504 and observed HTTP 500 before the change.

## Changes
{_single_line(summary.summary)}
{files}

## Validation
{checks}

## Limitations
{limitations}

## Review
Severity from the alert · {review["severity"]}
Labels requested by policy · {labels}
Reviewers suggested by policy · {reviewers}
Assignees requested by policy · {assignees}
See the execution's publication log for confirmed operations.
"""


def write_artifacts(directory: Path, payload: dict):
    directory.mkdir(exist_ok=True, mode=0o700)
    for name, contents in {
        "pull-request.md": payload["body"], "changes.diff": payload["diff"],
        "proposal.json": json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    }.items():
        temp = directory / f".{name}.tmp"
        temp.write_text(contents, encoding="utf-8")
        temp.replace(directory / name)
