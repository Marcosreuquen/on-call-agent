import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from packaging.version import Version

from app.agent.dependencies import FIXTURES, review
from app.api.main import create_app
from app.config.settings import Settings
from app.domain.dependencies import Advisory, Pin, assess, load_pins
from app.domain.incidents import Blocked
from app.integrations.osv import OSVClient


API_TOKEN = "incident-token-for-local-tests"
API_HEADERS = {"Authorization": f"Bearer {API_TOKEN}"}


def test_offline_review_finds_exact_matches_and_checks_candidate(tmp_path):
    fixture = FIXTURES / "requirements.lock"
    before = fixture.read_bytes()
    with TestClient(create_app(Settings(data=tmp_path, api_token=API_TOKEN)), headers=API_HEADERS) as client:
        response = client.post("/dependency-scans", json={"target": "osv-demo"})
        assert response.status_code == 202
        handle = response.json()["incident_id"]
        result = client.get(f"/incidents/{handle}/result").json()
        events = client.get(f"/incidents/{handle}/events").json()
    assert result["status"] == "ready_for_review", result
    assert result["advisory_source"] == "fixtures"
    assert result["pins_scanned"] == 3
    suggested, manual = result["findings"]
    assert suggested["locked_version"] == "1.2.0"
    assert suggested["advisories"][0]["id"] == "OSV-DEMO-001"
    assert suggested["reference"] == "evals/datasets/osv/requirements.lock#L1"
    assert suggested["proposed_version"] == "1.2.4"
    assert suggested["checks"] == [
        {"version": "1.2.3", "advisory_ids": ["OSV-DEMO-002"]},
        {"version": "1.2.4", "advisory_ids": []},
    ]
    assert manual["proposed_version"] is None
    assert manual["outcome"] == "manual_review"
    assert all(finding["package"] != "example-unaffected" for finding in result["findings"])
    assert any(event["type"] == "osv_inventory" for event in events)
    assert fixture.read_bytes() == before
    artifact = tmp_path / handle
    assert json.loads((artifact / "dependency-review.json").read_text()) == result
    assert "regenerate the lockfile" in (artifact / "dependency-review.md").read_text()


def test_fixture_results_cannot_be_used_for_actual_lockfile(tmp_path):
    with TestClient(create_app(Settings(data=tmp_path, api_token=API_TOKEN)), headers=API_HEADERS) as client:
        assert client.post("/dependency-scans", json={"target": "../../other"}).status_code == 422
        response = client.post("/dependency-scans", json={"target": "on-call-agent"}).json()
        result = client.get(f'/incidents/{response["incident_id"]}/result').json()
        assert result["status"] == "blocked"
        assert "live OSV" in result["reason"]


@pytest.mark.parametrize(("events", "version", "expected"), [
    ([{"introduced": "0"}, {"fixed": "2"}], "2", "unaffected"),
    ([{"introduced": "0"}, {"last_affected": "2"}], "2", "affected"),
    ([{"introduced": "1.1"}, {"limit": "2"}], "2", "unaffected"),
    ([{"introduced": "2"}, {"fixed": "1"}], "1", "uncertain"),
    ([{"introduced": "1"}, {"fixed": "2"}, {"introduced": "3"}, {"fixed": "4"}], "3.1", "affected"),
])
def test_osv_interval_boundaries(events, version, expected):
    item = Advisory.model_validate({
        "id": "OSV-DEMO-RANGE", "modified": "2026",
        "affected": [{"package": {"ecosystem": "PyPI", "name": "sample"},
                      "ranges": [{"type": "ECOSYSTEM", "events": events}]}],
    })
    assert assess(item, "sample", Version(version))[0] == expected


def test_uv_inventory_with_multiple_pins_and_unsupported_sources(tmp_path):
    path = tmp_path / "uv.lock"
    path.write_text("""
version = 1
[[package]]
name = "app"
version = "0.1.0"
source = { virtual = "." }
[[package]]
name = "Demo_Package"
version = "1.2.0"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "demo-package"
version = "2.0.0"
source = { registry = "https://pypi.org/simple" }
""")
    result = load_pins(path, "uv.lock")
    assert [(pin.package, str(pin.version)) for pin in result] == [("demo-package", "1.2.0"), ("demo-package", "2.0.0")]
    assert result[0].reference == "uv.lock#package[1]"
    path.write_text(path.read_text().replace("pypi.org", "private.example"))
    with pytest.raises(Blocked, match="non-PyPI"):
        load_pins(path, "uv.lock")


def test_osv_client_respects_batch_pagination_and_caches_detail():
    calls = []
    advisory = json.loads((FIXTURES / "advisories.json").read_text())[0]

    def route(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json=advisory)
        queries = json.loads(request.content)["queries"]
        assert queries[0]["package"]["ecosystem"] == "PyPI"
        if queries[0].get("page_token"):
            assert len(queries) == 1 and queries[0]["page_token"] == "next"
            return httpx.Response(200, json={"results": [{"vulns": [{"id": advisory["id"]}]}]})
        return httpx.Response(200, json={"results": [{"next_page_token": "next"}, {}]})

    async def run():
        async with httpx.AsyncClient(base_url="https://api.osv.dev", transport=httpx.MockTransport(route)) as client:
            source = OSVClient(client)
            queries = [("example-booking-provider", Version("1.2.0")), ("example-unaffected", Version("2.0"))]
            matches = await source.lookup(queries)
            assert [item.id for item in matches[queries[0]]] == [advisory["id"]]
            assert not matches[queries[1]]
            await source.lookup(queries)

    asyncio.run(run())
    assert sum(method == "GET" for method, _ in calls) == 1


def test_osv_incomplete_batch_is_blocked():
    async def run():
        def route(request):
            return httpx.Response(200, json={"results": []})

        async with httpx.AsyncClient(base_url="https://api.osv.dev", transport=httpx.MockTransport(route)) as client:
            await OSVClient(client).lookup([("sample", Version("1.0"))])

    with pytest.raises(Blocked, match="did not match"):
        asyncio.run(run())


def test_osv_disagreement_remains_manual_review():
    advisory = Advisory.model_validate({"id": "OSV-DEMO-UNCERTAIN", "modified": "2026", "affected": []})

    class Source:
        async def lookup(self, queries):
            return {query: [advisory] for query in queries}

    report = asyncio.run(review([Pin("example", Version("1.0"), "requirements.lock#L1")],
                                Source(), "live", lambda *args, **kwargs: None))
    assert report[0]["outcome"] == "manual_review"
    assert report[0]["proposed_version"] is None
    assert report[0]["advisories"][0]["status"] == "uncertain"


def test_osv_transient_errors_are_distinct_from_invalid_data():
    from app.domain.incidents import TransientFailure

    async def run():
        def route(request):
            return httpx.Response(503)

        async with httpx.AsyncClient(base_url="https://api.osv.dev", transport=httpx.MockTransport(route)) as client:
            await OSVClient(client).lookup([("sample", Version("1.0"))])

    with pytest.raises(TransientFailure, match="HTTP 503"):
        asyncio.run(run())
