#!/usr/bin/env python3
import argparse
import json
import socket
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from secrets import token_urlsafe
from threading import Thread

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/agent-api"))

from app.config.settings import BOOKING, Settings, settings_from_env

TERMINAL = {"ready_for_review", "blocked", "failed"}


@contextmanager
def local_server():
    from app.api.main import create_app

    listener = socket.socket()
    with listener:
        listener.bind(("127.0.0.1", 0))
        token = token_urlsafe(32)
        settings = Settings(store="sqlite", data=settings_from_env().data, api_token=token)
        server = uvicorn.Server(uvicorn.Config(create_app(settings), log_level="warning", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}", settings.data, token
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def wait_for_health(client):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            response = client.get("/health")
            response.raise_for_status()
            return response.json()
        except httpx.ConnectError:
            time.sleep(0.1)
    raise RuntimeError("La API no respondió en /health.")


def showcase(base: str, options, token: str, data: Path | None = None) -> int:
    deadline = time.monotonic() + options.wait
    if options.osv:
        alert = {"target": options.osv, "lockfile": options.lockfile}
    else:
        alert = json.loads(options.alert.read_text(encoding="utf-8"))
    with httpx.Client(base_url=base, timeout=8, trust_env=False,
                      headers={"Authorization": f"Bearer {token}"}) as client:
        health = wait_for_health(client)
        response = client.post("/dependency-scans" if options.osv else "/incidents", json=alert)
        response.raise_for_status()
        run = response.json()
        handle = run["incident_id"]
        mode = (f'OSV · {run["advisory_source"]}' if options.osv else
                f'{run["mode"]} · ' + ("modelo simulado" if run["simulated_model"] else "modelo conectado"))
        print(f'{run["alert_id"]} · {mode} · recuperación {health["retrieval"]}')
        print(f'Ejecución {handle} · {run["status"]}')
        cursor = 0
        while time.monotonic() < deadline:
            response = client.get(f"/incidents/{handle}/result")
            response.raise_for_status()
            result = response.json()
            response = client.get(f"/incidents/{handle}/events", params={"after": cursor, "limit": 100})
            response.raise_for_status()
            events = response.json()
            for event in events:
                if event["type"] == "started":
                    print(f'  {event["node"]}')
                elif options.details and event["type"] not in {"started", "completed"}:
                    print(" ", event["type"], json.dumps(event["data"], ensure_ascii=False))
                cursor = event["seq"]
            if result["status"] in TERMINAL and len(events) < 100:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError(f"Se agotó la espera. Consultá {base}/incidents/{handle}/result")

    print(f'Estado final · {result["status"]}')
    if result.get("reason"):
        print(result["reason"])
    for check in result.get("tests", []):
        print(f'  {check["stage"]} · exit {check["exit_code"]} · {check["backend"]}')
        if options.details:
            print(check["output"].rstrip())
    if options.details:
        for item in result.get("evidence", []):
            print(f'\n{item["ref"]} · {item["source"]}\n{item["text"]}')
    if options.osv:
        print(f'Pines revisados · {result.get("pins_scanned", 0)}')
        for finding in result.get("findings", []):
            proposal_text = finding["proposed_version"] or "revisión manual"
            print(f'  {finding["package"]} · {finding["locked_version"]} → {proposal_text}')
        if data and result["status"] == "ready_for_review":
            artifact = data / handle / "dependency-review.md"
            print(f"Artefacto · {artifact.relative_to(ROOT) if artifact.is_relative_to(ROOT) else artifact}")
    proposal = result.get("proposal")
    if proposal:
        print(f'PR · {proposal["title"]}')
        print(f'Publicación · {proposal["publication"]["status"]}')
        if proposal["publication"].get("url"):
            print(proposal["publication"]["url"])
        if data:
            artifact = data / handle / "pull-request.md"
            display_path = artifact.relative_to(ROOT) if artifact.is_relative_to(ROOT) else artifact
            print(f"Artefacto · {display_path}")
        if options.details:
            print(proposal["body"], proposal["diff"], sep="\n")
    if options.result:
        options.result.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if result["status"] == "ready_for_review" else 1


def main():
    parser = argparse.ArgumentParser(description="Ejecutá el incidente de Booking Demo y revisá su PR.")
    parser.add_argument("--url", help="API existente. Si se omite, inicia una API demo efímera en localhost.")
    parser.add_argument("--osv", choices=("osv-demo", "on-call-agent"), help="Revisa un lockfile con OSV.")
    parser.add_argument("--lockfile", choices=("requirements.lock", "requirements-embeddings.lock", "uv.lock"), default="requirements.lock")
    parser.add_argument("--alert", type=Path, default=BOOKING / "fixtures/alerts.json")
    parser.add_argument("--wait", type=int, default=130, help="Espera máxima en segundos.")
    parser.add_argument("--details", action="store_true", help="Muestra evidencia, eventos, pruebas, PR y diff.")
    parser.add_argument("--result", type=Path, help="Guarda la respuesta final de la API en JSON.")
    options = parser.parse_args()
    try:
        if options.url:
            configured = settings_from_env().api_token
            if not configured:
                raise RuntimeError("Configurá ONCALL_API_TOKEN para conectarte a una API existente.")
            return showcase(options.url, options, configured.get_secret_value())
        with local_server() as (base, data, token):
            return showcase(base, options, token, data)
    except (RuntimeError, OSError, httpx.HTTPError, ValueError) as exc:
        parser.exit(2, f"{type(exc).__name__} · {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
