#!/usr/bin/env python3
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/agent-api"))

from app.config.settings import BOOKING
from app.domain.incidents import Alert
from app.tools.mcp_client import collect


def print_event(event, **data):
    print(json.dumps({"event": event, **data}, ensure_ascii=False))


if __name__ == "__main__":
    alert = Alert.model_validate_json((BOOKING / "fixtures/alerts.json").read_text())
    evidence = asyncio.run(collect(alert, print_event, 12))
    print(json.dumps([item.model_dump() for item in evidence], indent=2, ensure_ascii=False))
