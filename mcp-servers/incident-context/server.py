import json
import re
from pathlib import Path

from mcp.server.fastmcp import FastMCP

BOOKING = Path(__file__).resolve().parents[2] / "apps" / "booking-demo"
mcp = FastMCP("incident-context")


def document(path: Path) -> dict[str, str]:
    return {"ref": str(path.relative_to(BOOKING)), "text": path.read_text()[:4000]}


@mcp.tool()
def get_service_info(service_name: str) -> list[dict[str, str]]:
    """Look up the local service architecture."""
    return [document(BOOKING / "docs/architecture.md")] if service_name == "booking-demo" else []


@mcp.tool()
def get_incident_logs(incident_id: str) -> list[dict[str, str]]:
    """Return structured fixture logs for the exact incident ID."""
    logs = json.loads((BOOKING / "fixtures/logs.json").read_text()).get(incident_id, [])
    return [{"ref": f"fixtures/logs.json#/{incident_id}/{index}", "text": json.dumps(entry)}
            for index, entry in enumerate(logs)]


@mcp.tool()
def search_previous_incidents(query: str) -> list[dict[str, str]]:
    """Search fictional incidents by keyword."""
    words = set(re.findall(r"\w+", query[:300].lower()))
    return [doc for path in sorted((BOOKING / "incidents").glob("*.md"))
            if words.intersection(re.findall(r"\w+", (doc := document(path))["text"].lower()))]


@mcp.tool()
def get_runbook(service_name: str) -> list[dict[str, str]]:
    """Retrieve the service runbook."""
    return [document(BOOKING / "docs/timeout-runbook.md")] if service_name == "booking-demo" else []


if __name__ == "__main__":
    mcp.run(transport="stdio")
