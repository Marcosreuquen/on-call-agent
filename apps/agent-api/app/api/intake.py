import asyncio
import json
from collections.abc import Mapping
from secrets import compare_digest
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.config.settings import Settings
from app.domain.dependencies import ScanRequest
from app.domain.incidents import Alert, Status
from app.integrations.monitoring import MonitorAdapter
from app.observability.redaction import redact

MAX_BODY = 4096
MAX_WEBHOOK_BODY = 65536


async def read_body(request: Request, limit: int) -> bytearray:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "alert_too_large")
        data.extend(chunk)
    return data


def run_worker(operation, *args, **kwargs):
    # The worker owns its event loop; SQL operations never block the API loop.
    asyncio.run(operation(*args, **kwargs))


async def dispatch_batch(tasks):
    await asyncio.gather(*(task() for task in tasks))


def _submit(store, settings, alert, dedupe_key, operation, args, kwargs, payload):
    alert.summary = redact(alert.summary)
    durable = settings.store_backend == "postgres"
    if durable:
        identifier, created = store.reserve(alert, settings.mode, dedupe_key, job=payload)
    else:
        identifier, created = store.reserve(alert, settings.mode, dedupe_key)
    if identifier is None:
        return None, None
    if created:
        task = None
        if not durable:
            store.event(identifier, "api", "received", alert_id=alert.alert_id, mode=settings.mode,
                        source=alert.source)
            task = (operation, (store, settings, identifier, alert, *args), kwargs)
        return {"incident_id": identifier, "alert_id": alert.alert_id, "status": Status.RECEIVED,
                "mode": settings.mode, "duplicate": False}, task
    existing = store.get(identifier)
    return {"incident_id": identifier, "alert_id": alert.alert_id, "status": existing["status"],
            "mode": existing["mode"], "duplicate": True}, None


def routes(settings: Settings, monitors: Mapping[str, MonitorAdapter], authorize):
    router = APIRouter()

    async def enqueue(request, background, alert, operation, *args, dedupe_key=None, scan=None, **kwargs):
        payload = {"kind": alert.kind, "rag": settings.rag}
        if scan is not None:
            payload.update(scan=scan.model_dump(), osv_source=settings.osv_source)
        elif settings.mode == "connected" and settings.publish:
            payload["publication"] = {"repo": settings.github_repo, "base": settings.github_base}
        ticket, worker = await run_in_threadpool(_submit, request.app.state.store, settings, alert,
                                                 dedupe_key, operation, args, kwargs, payload)
        if worker:
            task, task_args, task_kwargs = worker
            background.add_task(run_worker, task, *task_args, **task_kwargs)
        return ticket

    @router.post("/incidents", status_code=202, dependencies=[Depends(authorize)], openapi_extra={"requestBody": {
        "required": True, "content": {"application/json": {"schema": Alert.model_json_schema()}},
    }})
    async def create_incident(request: Request, background: BackgroundTasks):
        from app.agent.booking import execute

        try:
            alert = Alert.model_validate_json(await read_body(request, MAX_BODY))
        except ValidationError:
            raise HTTPException(422, "invalid_alert") from None
        if alert.kind != "operational":
            raise HTTPException(422, "use_dependency_scans")
        alert.source = "api"
        alert.observed_at = None
        ticket = await enqueue(request, background, alert, execute)
        if not ticket:
            raise HTTPException(429, "too_many_active_runs")
        ticket.pop("duplicate")
        return {**ticket, "simulated_model": settings.mode == "demo"}

    @router.post("/dependency-scans", status_code=202, dependencies=[Depends(authorize)], openapi_extra={"requestBody": {
        "required": True, "content": {"application/json": {"schema": ScanRequest.model_json_schema()}},
    }})
    async def scan_dependencies(request: Request, background: BackgroundTasks):
        from app.agent.dependencies import execute_scan

        try:
            scan = ScanRequest.model_validate_json(await read_body(request, MAX_BODY))
        except ValidationError:
            raise HTTPException(422, "invalid_scan") from None
        alert = Alert(alert_id=f"dependency-{uuid4().hex}", service=scan.target,
                      severity="unknown", summary=f"Dependency inventory scan for {scan.target}",
                      kind="dependency", source="osv")
        ticket = await enqueue(request, background, alert, execute_scan, scan, scan=scan)
        if not ticket:
            raise HTTPException(429, "too_many_active_runs")
        return {**ticket, "kind": "dependency", "advisory_source": settings.osv_source}

    @router.post("/webhooks/{provider}", status_code=202)
    async def webhook(provider: str, request: Request, background: BackgroundTasks):
        from app.agent.booking import execute

        adapter = monitors.get(provider)
        if adapter is None or not settings.webhook_token:
            raise HTTPException(404, "webhook_not_configured")
        expected = f"Bearer {settings.webhook_token.get_secret_value()}".encode()
        if not compare_digest(request.headers.get("authorization", "").encode(), expected):
            raise HTTPException(401, "invalid_webhook_token")
        try:
            payload = json.loads(await read_body(request, MAX_WEBHOOK_BODY))
            if not isinstance(payload, dict):
                raise ValueError
            alerts = adapter.alerts(payload)
        except (TypeError, ValueError):
            raise HTTPException(422, "invalid_webhook_payload") from None
        accepted, pending = [], []
        deliveries = BackgroundTasks()
        for alert in alerts:
            alert.source = provider
            ticket = await enqueue(request, deliveries, alert, execute, monitor=adapter,
                                   dedupe_key=f"{provider}:{alert.service}:{alert.alert_id}")
            if ticket:
                accepted.append(ticket)
            else:
                pending.append(alert.alert_id)
        if deliveries.tasks:
            background.add_task(dispatch_batch, deliveries.tasks)
        response = {"accepted": accepted, "pending": pending}
        # A retry can safely resubmit a whole batch after any accepted alerts finish.
        if pending:
            return JSONResponse(status_code=503, content=response, headers={"Retry-After": "5"})
        return response

    return router
