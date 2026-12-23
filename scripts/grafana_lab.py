"""Trigger actual failed Booking requests and follow the incident created by Grafana."""
import argparse
import json
import os
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
TERMINAL = {"ready_for_review", "blocked", "failed"}


def run(args):
    directory = Path(os.environ.get("ONCALL_SECRET_DIR", ".secrets"))
    token = (ROOT / directory / "api_token").read_text(encoding="utf-8").strip()
    with (
        httpx.Client(base_url=args.api, headers={"Authorization": f"Bearer {token}"}, timeout=8,
                     trust_env=False) as api,
        httpx.Client(base_url=args.booking, timeout=8, trust_env=False) as booking,
    ):
        def recent():
            response = api.get("/incidents", params={"source": "grafana"})
            response.raise_for_status()
            return response.json()

        prior = {run["id"] for run in recent()}
        healthy = booking.post("/bookings", json={"reference": "demo-ok"})
        assert healthy.status_code == 201, healthy.status_code
        time.sleep(5)  # Let Prometheus record a baseline sample.
        statuses = []
        for _ in range(6):
            response = booking.post("/bookings", json={"reference": "fixture-timeout"})
            statuses.append(response.status_code)
            time.sleep(0.4)
        assert statuses == [500] * 6, statuses
        print("Booking · HTTP 201 normal y 6 respuestas HTTP 500 por timeout", flush=True)
        deadline = time.monotonic() + args.wait
        handle = None
        while time.monotonic() < deadline:
            if handle is None:
                handle = next((run["id"] for run in recent()
                               if run["service"] == "booking-demo" and run["id"] not in prior), None)
                if handle:
                    print(f"Grafana → webhook autenticado → cola PostgreSQL · {handle}", flush=True)
            if handle:
                response = api.get(f"/incidents/{handle}/result")
                response.raise_for_status()
                result = response.json()
                if result["status"] in TERMINAL:
                    break
            time.sleep(1)
        else:
            raise RuntimeError("Grafana no generó una nueva ejecución a tiempo. Verificá que la regla haya vuelto a Normal.")
        if result["status"] != "ready_for_review":
            raise RuntimeError(f'Incidente {result["status"]} · {result.get("reason")}')
        assert any(doc["ref"].startswith("monitor/booking-live/") for doc in result["evidence"])
        assert [test["exit_code"] for test in result["tests"]][-3:] == [1, 0, 0]
        publication = result["proposal"]["publication"]
        print("Worker · evidencia de Booking en vivo · baseline 1, regression 0, suite 0")
        print(f'PR · {publication["status"]} · {result["proposal"]["title"]}')
        if publication.get("url"):
            print(publication["url"])
        if args.expect_draft and not (publication.get("url") and publication.get("draft")):
            raise RuntimeError("La ejecución no confirmó la creación de un borrador remoto.")
        if args.output:
            destination = args.output / handle
            destination.mkdir(parents=True, exist_ok=True, mode=0o700)
            (destination / "pull-request.md").write_text(result["proposal"]["body"], encoding="utf-8")
            (destination / "changes.diff").write_text(result["proposal"]["diff"], encoding="utf-8")
            (destination / "result.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
            print(f"Artefactos · {destination}")
        if args.details:
            print(result["proposal"]["body"])
            print(result["proposal"]["diff"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--booking", default="http://127.0.0.1:18081")
    parser.add_argument("--wait", type=int, default=150)
    parser.add_argument("--details", action="store_true")
    parser.add_argument("--output", type=Path, help="Export the local proposal, diff and execution result.")
    parser.add_argument("--expect-draft", action="store_true")
    run(parser.parse_args())
