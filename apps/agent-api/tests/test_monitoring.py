from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config.settings import Settings

HEADERS = {"Authorization": "Bearer contract-token"}
DATADOG = {
    "alert_id": "booking-timeout-001", "status": "Triggered", "service": "booking-demo",
    "severity": "P2", "summary": "HTTP 500 on booking after upstream timeout",
}


API_TOKEN = "incident-token-for-local-tests"
API_HEADERS = {"Authorization": f"Bearer {API_TOKEN}"}


def test_datadog_webhook_is_authenticated_and_deduplicates(tmp_path):
    with TestClient(create_app(Settings(data=tmp_path, webhook_token="contract-token", api_token=API_TOKEN)), headers=API_HEADERS) as client:
        assert client.post("/webhooks/datadog", json=DATADOG).status_code == 401
        initial = client.post("/webhooks/datadog", headers=HEADERS, json=DATADOG)
        assert initial.status_code == 202
        first = initial.json()["accepted"][0]
        assert not first["duplicate"]
        repeat = client.post("/webhooks/datadog", headers=HEADERS, json=DATADOG).json()["accepted"][0]
        assert repeat["duplicate"] and repeat["incident_id"] == first["incident_id"]
        run = client.get(f"/incidents/{first['incident_id']}").json()
    assert run["status"] == "ready_for_review"
    assert run["alert"]["severity"] == "high"
    assert run["alert"]["source"] == "datadog"


def test_grafana_group_maps_firing_and_ignores_resolved(tmp_path):
    firing = {"status": "firing", "fingerprint": "alpha", "startsAt": "2026-04-01T10:00:00Z",
              "labels": {"service": "booking-demo", "severity": "warning", "alertname": "Timeout"}}
    resolved = {**firing, "status": "resolved", "fingerprint": "beta"}
    group = {"alerts": [firing, resolved]}
    with TestClient(create_app(Settings(data=tmp_path, webhook_token="contract-token", api_token=API_TOKEN)), headers=API_HEADERS) as client:
        reply = client.post("/webhooks/grafana", headers=HEADERS, json=group)
        assert reply.status_code == 202
        accepted = reply.json()["accepted"]
        assert len(accepted) == 1
        run = client.get(f'/incidents/{accepted[0]["incident_id"]}').json()
        assert run["alert"]["source"] == "grafana"
        assert run["alert"]["severity"] == "medium"
        assert client.post("/webhooks/grafana", headers=HEADERS,
                           json={**group, "truncatedAlerts": 1}).status_code == 422


def test_webhook_disabled_by_default(tmp_path):
    with TestClient(create_app(Settings(data=tmp_path, api_token=API_TOKEN)), headers=API_HEADERS) as client:
        assert client.post("/webhooks/datadog", headers=HEADERS, json=DATADOG).status_code == 404


def test_custom_adapter_can_supply_correlated_read_only_evidence(tmp_path):
    import json

    from app.domain.incidents import Alert, Evidence

    class CustomAdapter:
        def alerts(self, payload):
            return [Alert(alert_id="custom-missing-fixture-log", service="booking-demo", severity="high",
                          summary=payload["summary"], source="custom")]

        async def evidence(self, alert):
            assert alert.alert_id == "custom-missing-fixture-log"
            return [Evidence(ref="monitor/custom/event-1", text=json.dumps({
                "event": "upstream_timeout", "exception": "ProviderTimeout", "status": 500,
                "password": "example-secret",
            }), source="custom")]

    settings = Settings(data=tmp_path, webhook_token="contract-token", api_token=API_TOKEN)
    with TestClient(create_app(settings,
                               monitors={"custom": CustomAdapter()}), headers=API_HEADERS) as client:
        reply = client.post("/webhooks/custom", headers=HEADERS, json={"summary": DATADOG["summary"]})
        assert reply.status_code == 202
        handle = reply.json()["accepted"][0]["incident_id"]
        result = client.get(f"/incidents/{handle}/result").json()
    assert result["status"] == "ready_for_review"
    assert "monitor/custom/event-1" in result["hypothesis"]["refs"]
    assert "example-secret" not in json.dumps(result)


def test_webhook_capacity_retry_keeps_accepted_incident(tmp_path):
    settings = Settings(data=tmp_path, webhook_token="contract-token", max_active_runs=1, api_token=API_TOKEN)
    initial = {"status": "firing", "fingerprint": "first", "startsAt": "2026-04-01T10:00:00Z",
               "labels": {"service": "booking-demo", "alertname": "Timeout"}}
    payload = {"alerts": [initial, {**initial, "fingerprint": "second"}]}
    with TestClient(create_app(settings), headers=API_HEADERS) as client:
        first = client.post("/webhooks/grafana", headers=HEADERS, json=payload)
        assert first.status_code == 503
        assert len(first.json()["pending"]) == 1
        retry = client.post("/webhooks/grafana", headers=HEADERS, json=payload)
        assert retry.status_code == 202
        prior, new = retry.json()["accepted"]
    assert prior["duplicate"] and not new["duplicate"]
    assert prior["incident_id"] == first.json()["accepted"][0]["incident_id"]


def test_grafana_uses_live_evidence_near_alert_and_excludes_request_data():
    import asyncio
    import json

    import httpx

    from app.integrations.monitoring import GrafanaAdapter

    event = {
        "id": "a" * 32, "timestamp": "2026-01-01T10:00:00Z", "event": "upstream_timeout",
        "exception": "ProviderTimeout", "status": 500, "route": "/bookings",
        "reference": "private-booking-reference",
    }

    def respond(request):
        assert request.url == httpx.URL("http://booking:8000/_lab/timeouts")
        return httpx.Response(200, json=[
            {**event, "timestamp": "2026-01-01T09:50:00Z"},
            {**event, "id": "b" * 32, "route": "/unrelated"},
            event,
        ])

    adapter = GrafanaAdapter("http://booking:8000/_lab/timeouts", transport=httpx.MockTransport(respond))
    alert = adapter.alerts({"alerts": [{
        "status": "firing", "fingerprint": "booking-lab", "startsAt": "2026-01-01T10:00:10Z",
        "labels": {"service": "booking-demo"},
    }]})[0]
    evidence = asyncio.run(adapter.evidence(alert))
    assert [item.ref for item in evidence] == ["monitor/booking-live/" + "a" * 32]
    assert json.loads(evidence[0].text)["status"] == 500
    assert "private-booking-reference" not in evidence[0].text
