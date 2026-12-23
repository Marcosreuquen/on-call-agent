import hashlib
import re
from collections.abc import Mapping
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from app.domain.incidents import Alert, Evidence


class MonitorAdapter(Protocol):
    """Convert provider notifications and optionally supply read-only evidence."""

    def alerts(self, payload: dict) -> list[Alert]: ...

    async def evidence(self, alert: Alert) -> list[Evidence]: ...


class WebhookAdapter:
    async def evidence(self, alert: Alert) -> list[Evidence]:
        return []


def _id(value: str) -> str:
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", value):
        return value
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _severity(value: str):
    return {
        "critical": "critical", "high": "high", "medium": "medium", "warning": "medium",
        "low": "low", "info": "low", "p1": "critical", "p2": "high", "p3": "medium",
        "p4": "low", "p5": "low",
    }.get(value.strip().lower(), "unknown")


class DatadogPayload(BaseModel):
    alert_id: str = Field(min_length=1, max_length=256)
    status: str = Field(min_length=1, max_length=48)
    service: str = Field(min_length=1, max_length=64)
    severity: str = Field(default="", max_length=32)
    summary: str = Field(min_length=1, max_length=300)


class DatadogAdapter(WebhookAdapter):
    def alerts(self, payload):
        entry = DatadogPayload.model_validate(payload)
        status = entry.status.strip().lower()
        if status in {"recovered", "resolved", "ok", "renotify"}:
            return []
        if status not in {"triggered", "re-triggered", "warn", "re-warn", "warning", "alert", "no data", "re-no data"}:
            raise ValueError("Unsupported Datadog transition.")
        return [Alert(alert_id=_id(entry.alert_id), service=entry.service,
                      severity=_severity(entry.severity), summary=entry.summary, source="datadog")]


class GrafanaEntry(BaseModel):
    status: Literal["firing", "resolved"]
    fingerprint: str = Field(min_length=1, max_length=128)
    startsAt: str = Field(min_length=1, max_length=64)
    labels: dict[str, str]
    annotations: dict[str, str] = Field(default_factory=dict)


class GrafanaPayload(BaseModel):
    alerts: list[GrafanaEntry] = Field(max_length=32)
    truncatedAlerts: int = Field(0, ge=0)


class GrafanaAdapter(WebhookAdapter):
    def alerts(self, payload):
        group = GrafanaPayload.model_validate(payload)
        if group.truncatedAlerts:
            raise ValueError("Grafana did not send the complete alert group.")
        alerts = []
        for entry in group.alerts:
            if entry.status != "firing":
                continue
            service = entry.labels.get("service", "")
            alerts.append(Alert(
                alert_id=_id(entry.labels.get("oncall_alert_id") or f"{entry.fingerprint}:{entry.startsAt}"),
                service=service, severity=_severity(entry.labels.get("severity", "")),
                summary=(entry.annotations.get("summary") or entry.labels.get("alertname") or "Grafana alert")[:300],
                source="grafana",
            ))
        return alerts


DEFAULT_MONITORS: Mapping[str, MonitorAdapter] = {
    "datadog": DatadogAdapter(),
    "grafana": GrafanaAdapter(),
}
