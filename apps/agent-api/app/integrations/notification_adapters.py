"""Outbound adapters. The configured destination never comes from an alert or model."""
import asyncio
import hashlib
import re
from collections.abc import Callable
from html import escape
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from app.integrations.notifications import Delivery

TITLE = "On-call Agent · PR listo para revisión"


class NotificationAdapter(Protocol):
    channel: str
    destination: str

    async def send(self, message: dict) -> Delivery: ...


def _lines(message):
    return [
        f'Alerta [{message["severity"]}] · {message["service"]} · {message["alert_id"]}',
        message["alert"],
        f'Corrección · {message["fix"]}',
        f'Ejecución · {message["incident_id"]}',
    ]


def _plain(message):
    return "\n".join([*_lines(message), f'PR en borrador · {message["pr_url"]}'])


def _chat_text(text):
    return re.sub(r"([\\`*_~\[\]()<>])", r"\\\1", text).replace("@", "＠")


def slack(message):
    return {
        "text": escape(f"{TITLE}\n{_plain(message)}", quote=False),
        "mrkdwn": False,
        "blocks": [
            {"type": "section", "text": {"type": "plain_text", "text": "\n".join([TITLE, *_lines(message)])}},
            {"type": "actions", "elements": [{
                "type": "button", "text": {"type": "plain_text", "text": "Abrir PR en GitHub"},
                "url": message["pr_url"], "action_id": "open_oncall_pr",
            }]},
        ],
    }


def google_chat(message):
    return {"text": "\n".join([TITLE, *map(_chat_text, _lines(message)), message["pr_url"]])}


def teams(message):
    return {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "contentUrl": None,
            "content": {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard",
                "version": "1.2",
                "body": [
                    {"type": "TextBlock", "text": TITLE, "wrap": True, "weight": "Bolder"},
                    *[{"type": "TextBlock", "text": _chat_text(line), "wrap": True} for line in _lines(message) if line],
                ],
                "actions": [{"type": "Action.OpenUrl", "title": "Abrir PR en GitHub", "url": message["pr_url"]}],
            },
        }],
    }


def discord(message):
    return {
        "allowed_mentions": {"parse": []},
        "embeds": [{"title": TITLE, "description": "\n".join(map(_chat_text, _lines(message))),
                    "url": message["pr_url"]}],
    }


def generic_webhook(message):
    return {"type": "incident.draft_ready", **message}


FORMATTERS: dict[str, Callable[[dict], dict]] = {
    "slack": slack, "google_chat": google_chat, "teams": teams, "discord": discord, "webhook": generic_webhook,
}


class HttpNotification:
    def __init__(self, channel, url, identity, formatter, *, api_key=None, transport=None):
        self.channel = channel
        self.destination = f"{channel}:{hashlib.sha256(identity.encode()).hexdigest()}"
        self._url = url
        self._formatter = formatter
        self._api_key = api_key
        self._transport = transport

    async def send(self, message):
        headers = {}
        if self.channel == "email":
            headers = {
                "Authorization": f"Bearer {self._api_key}",
                "Idempotency-Key": f'oncall-draft/{message["incident_id"]}',
            }
        elif self.channel == "webhook":
            headers["X-Oncall-Event-ID"] = message["incident_id"]

        # The high-level HTTPX logger prints the request URL, which is a credential for webhooks.
        transport = self._transport or httpx.AsyncHTTPTransport(trust_env=False)
        try:
            async with transport, asyncio.timeout(12):
                request = httpx.Request(
                    "POST", self._url, headers=headers, json=self._formatter(message),
                    extensions={"timeout": {"connect": 4, "read": 7, "write": 4, "pool": 4}},
                )
                response = await transport.handle_async_request(request)
                try:
                    code = response.status_code
                    if code == 429:
                        after = response.headers.get("Retry-After", "")
                        seconds = min(900, int(after)) if re.fullmatch(r"[0-9]{1,6}", after) else 0
                        return Delivery("retry", "Destination rate limited the delivery.", code, seconds)
                    if not response.is_success:
                        status = "unconfirmed" if code >= 500 else "failed"
                        return Delivery(status, "Destination did not confirm delivery.", code)
                    if self.channel == "slack":
                        answer = bytearray()
                        async for chunk in response.aiter_bytes():
                            answer.extend(chunk[:33])
                            if len(answer) > 32:
                                break
                        if code != 200 or answer.strip() != b"ok":
                            return Delivery("unconfirmed", "Slack response did not acknowledge delivery.", code)
                    return Delivery("sent", http_status=code)
                finally:
                    await response.aclose()
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return Delivery("retry", "Could not connect to the destination.")
        except (httpx.TransportError, TimeoutError):
            return Delivery("unconfirmed", "Connection ended before the destination confirmed delivery.")


def configured_notifier(settings, transport=None) -> NotificationAdapter | None:
    channel = settings.notification_channel
    if channel is None or settings.mode != "connected" or not settings.publish:
        return None
    if channel == "email":
        if not settings.notification_email_key or not settings.notification_email_from or not settings.notification_email_to:
            raise ValueError("Email requires ONCALL_NOTIFICATION_EMAIL_KEY, _FROM and _TO.")
        sender, recipient = settings.notification_email_from, settings.notification_email_to
        for address in (sender, recipient):
            if not re.fullmatch(r"[^@\s,<>]+@[^@\s,<>]+\.[^@\s,<>]+", address):
                raise ValueError("Notification email sender and recipient must be email addresses.")
        def email(message):
            return {"from": sender, "to": [recipient], "subject": TITLE, "text": _plain(message)}
        return HttpNotification(channel, "https://api.resend.com/emails", f"{sender}\0{recipient}", email,
                                api_key=settings.notification_email_key.get_secret_value(), transport=transport)

    if not settings.notification_webhook_url:
        raise ValueError("Webhook notification requires ONCALL_NOTIFICATION_WEBHOOK_URL.")
    url = settings.notification_webhook_url.get_secret_value()
    try:
        parsed = urlsplit(url)
        httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("Notification webhook URL is invalid.") from None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("Notification webhook must be an HTTPS URL without userinfo or a fragment.")
    return HttpNotification(channel, url, url, FORMATTERS[channel], transport=transport)
