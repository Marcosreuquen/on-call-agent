from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.auth import incident_auth
from app.api.intake import routes
from app.config.settings import Settings, settings_from_env
from app.integrations.monitoring import MonitorAdapter, configured_monitors
from app.persistence.factory import open_store


def create_app(settings: Settings | None = None,
               monitors: Mapping[str, MonitorAdapter] | None = None) -> FastAPI:
    settings = settings or settings_from_env()
    authorize = incident_auth(settings)

    @asynccontextmanager
    async def lifespan(app):
        if not settings.api_token:
            raise RuntimeError("Incident API startup requires ONCALL_API_TOKEN.")
        if settings.webhook_token and settings.webhook_token == settings.api_token:
            raise RuntimeError("Incident API and monitoring webhooks require separate tokens.")
        with open_store(settings) as store:
            app.state.store = store
            yield

    api = FastAPI(title="On-call Agent", version="0.3.0", lifespan=lifespan)
    api.include_router(routes(settings, configured_monitors(settings) if monitors is None else monitors, authorize))

    @api.exception_handler(HTTPException)
    async def http_error(request, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.detail}, headers=exc.headers)

    @api.exception_handler(RequestValidationError)
    async def request_error(request, exc):
        return JSONResponse(status_code=422, content={"error": "invalid_request"})

    def find(request, incident_id):
        run = request.app.state.store.get(incident_id)
        if run is None:
            raise HTTPException(404, "incident_not_found")
        return run

    @api.get("/health")
    def health():
        return {"status": "ok", "mode": settings.mode, "simulated_model": settings.mode == "demo",
                "retrieval": settings.rag, "persistence": settings.store_backend,
                "execution": "postgres_queue" if settings.store_backend == "postgres" else "inline",
                "osv": settings.osv_source, "monitor_webhooks_enabled": bool(settings.webhook_token), "publication_enabled": settings.mode == "connected" and settings.publish,
                "missing_connected_config": [
                    name for name, value in (
                        ("OPENAI_API_KEY", settings.openai_api_key),
                        ("ONCALL_GITHUB_REPO", settings.github_repo if settings.publish else True),
                        ("GITHUB_TOKEN", settings.github_token if settings.publish else True),
                    ) if settings.mode == "connected" and not value
                ]}

    @api.get("/incidents", dependencies=[Depends(authorize)])
    def recent_incidents(request: Request, source: Annotated[str, Query(pattern=r"^[a-z][a-z0-9-]{0,31}$")],
                         limit: Annotated[int, Query(ge=1, le=50)] = 20):
        return request.app.state.store.recent(source, limit)

    @api.get("/incidents/{incident_id}", dependencies=[Depends(authorize)])
    def get_incident(request: Request, incident_id: str):
        run = find(request, incident_id)
        run.pop("result")
        return run

    @api.get("/incidents/{incident_id}/events", dependencies=[Depends(authorize)])
    def get_events(request: Request, incident_id: str, after: Annotated[int, Query(ge=0)] = 0,
                   limit: Annotated[int, Query(ge=1, le=100)] = 100):
        run = find(request, incident_id)
        return request.app.state.store.events(incident_id, after, limit, run["alert"]["alert_id"])

    @api.get("/incidents/{incident_id}/result", dependencies=[Depends(authorize)])
    def get_result(request: Request, incident_id: str):
        run = find(request, incident_id)
        if run["result"] is not None:
            return run["result"]
        pending = {"status": run["status"], "mode": run["mode"], "pending": True}
        if "queue" in run:
            pending["queue"] = run["queue"]
        return pending

    return api


app = create_app()
