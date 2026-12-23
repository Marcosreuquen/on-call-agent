import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from app.config.settings import Settings
from app.domain.incidents import Alert
from app.integrations.notification_adapters import configured_notifier
from app.integrations.notifications import completion_message

ID = "0123456789abcdef0123456789abcdef"
PR = "https://github.com/owner/repo/pull/7"
ALERT = Alert(alert_id="alert-07", service="booking-demo", severity="high", summary="Timeout de <@here>")
JOB = SimpleNamespace(mode="connected", identifier=ID, alert=ALERT)
RESULT = {"status": "ready_for_review", "proposal": {
    "summary": "Devuelve 504 cuando el proveedor agota el plazo",
    "publication": {"status": "draft_opened", "draft": True, "url": PR},
}}
HOOK = "https://notify.example.test/fixture-webhook-secret"


@pytest.mark.parametrize("channel", ["slack", "google_chat", "teams", "discord", "webhook", "email"])
def test_notification_contract(channel, caplog):
    received = []

    def respond(request):
        body = json.loads(request.content)
        received.append(body)
        assert request.method == "POST"
        assert channel == "email" or request.url == HOOK
        text = json.dumps(body, ensure_ascii=False)
        assert "alert-07" in text and "booking-demo" in text and "Devuelve 504" in text and PR in text
        if channel == "email":
            assert request.url == "https://api.resend.com/emails"
            assert request.headers["Authorization"] == "Bearer fixture-mail-secret"
            assert request.headers["Idempotency-Key"] == f"oncall-draft/{ID}"
            assert body["to"] == ["incident@example.test"]
        elif channel == "slack":
            assert body["blocks"][0]["text"]["type"] == "plain_text"
        elif channel == "discord":
            assert body["allowed_mentions"] == {"parse": []}
        elif channel == "teams":
            assert body["attachments"][0]["content"]["actions"][0]["url"] == PR
        elif channel == "webhook":
            assert request.headers["X-Oncall-Event-ID"] == ID
            assert body["type"] == "incident.draft_ready"
        return httpx.Response(202 if channel == "teams" else 200, text="ok")

    settings = Settings(mode="connected", publish=True, notification_channel=channel, notification_webhook_url=HOOK,
                        notification_email_key="fixture-mail-secret", notification_email_from="oncall@example.test",
                        notification_email_to="incident@example.test")
    adapter = configured_notifier(settings, httpx.MockTransport(respond))
    payload = completion_message(JOB, RESULT, "Owner/Repo")
    with caplog.at_level(logging.INFO):
        delivery = asyncio.run(adapter.send(payload))
    assert delivery.status == "sent" and len(received) == 1
    assert HOOK not in caplog.text and "fixture-mail-secret" not in caplog.text


def test_notification_needs_a_confirmed_draft_on_the_configured_repository():
    assert completion_message(JOB, RESULT, "different/repo") is None
    assert completion_message(JOB, {**RESULT, "status": "blocked"}, "owner/repo") is None
    assert completion_message(SimpleNamespace(mode="demo"), RESULT, "owner/repo") is None
    assert configured_notifier(Settings(mode="connected", publish=True)) is None


@pytest.mark.parametrize(("code", "body", "status"), [(429, "rate limited", "retry"),
    (500, "upstream error", "unconfirmed"), (403, "denied", "failed"), (200, "malformed", "unconfirmed")])
def test_delivery_classification(code, body, status):
    transport = httpx.MockTransport(lambda request: httpx.Response(code, text=body, headers={"Retry-After": "15"}))
    settings = Settings(mode="connected", publish=True, notification_channel="slack", notification_webhook_url=HOOK)
    result = asyncio.run(configured_notifier(settings, transport).send(completion_message(JOB, RESULT, "owner/repo")))
    assert result.status == status
    if status == "retry":
        assert result.retry_after == 15
