"""Instrument the intentionally broken Booking fixture for the local Grafana lab."""
import json
import logging
from collections import deque
from datetime import UTC, datetime
from uuid import uuid4

from fastapi.responses import JSONResponse, PlainTextResponse

from app.main import app as booking
from app.provider import ProviderTimeout

LOGGER = logging.getLogger("uvicorn.error")
REQUESTS = {code: 0 for code in (201, 422, 500)}
TIMEOUTS = deque(maxlen=40)


async def app(scope, receive, send):
    if scope["type"] != "http":
        await booking(scope, receive, send)
        return
    path = scope["path"]
    if path == "/metrics":
        samples = "\n".join(f'booking_http_requests_total{{status="{status}"}} {count}'
                            for status, count in REQUESTS.items())
        response = PlainTextResponse(f"# TYPE booking_http_requests_total counter\n{samples}\n")
        await response(scope, receive, send)
        return
    if path == "/_lab/timeouts":
        await JSONResponse(list(TIMEOUTS))(scope, receive, send)
        return
    if path != "/bookings":
        await booking(scope, receive, send)
        return

    status = None

    async def observe(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        await send(message)

    try:
        await booking(scope, receive, observe)
    except ProviderTimeout:
        if status == 500:
            event = {"id": uuid4().hex, "timestamp": datetime.now(UTC).isoformat(),
                     "event": "upstream_timeout", "exception": "ProviderTimeout",
                     "status": status, "route": path}
            TIMEOUTS.append(event)
            LOGGER.info(json.dumps(event))
        raise
    finally:
        if status in REQUESTS:
            REQUESTS[status] += 1
