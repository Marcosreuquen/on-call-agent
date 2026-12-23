import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config.settings import Settings

TOKEN = "local-incident-bearer-for-tests"


@pytest.mark.parametrize(("method", "path"), [
    ("POST", "/incidents"),
    ("POST", "/dependency-scans"),
    ("GET", "/incidents/unknown"),
    ("GET", "/incidents/unknown/events"),
    ("GET", "/incidents/unknown/result"),
])
def test_incident_routes_require_bearer(tmp_path, method, path):
    settings = Settings(data=tmp_path, api_token=TOKEN, webhook_token="independent-webhook-token")
    with TestClient(create_app(settings)) as client:
        for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer wrong"},
                        {"Authorization": "Bearer independent-webhook-token"}):
            response = client.request(method, path, headers=headers)
            assert response.status_code == 401
            assert response.headers["WWW-Authenticate"] == "Bearer"
            assert response.json() == {"error": "invalid_api_token"}
        response = client.request(method, path, headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == (404 if method == "GET" else 422)
        operation = client.get("/openapi.json").json()["paths"][path.replace("unknown", "{incident_id}")][method.lower()]
        assert {"IncidentBearer": []} in operation["security"]
        assert client.get("/health").status_code == 200


def test_persistent_api_fails_closed_when_unconfigured(tmp_path):
    with pytest.raises(RuntimeError, match="ONCALL_API_TOKEN"):
        with TestClient(create_app(Settings(data=tmp_path))):
            pytest.fail("Incident API started without authentication configuration.")


def test_webhook_and_api_require_different_tokens(tmp_path):
    with pytest.raises(RuntimeError, match="separate tokens"):
        with TestClient(create_app(Settings(data=tmp_path, api_token=TOKEN, webhook_token=TOKEN))):
            pytest.fail("Incident API started with a reused webhook token.")


def test_incident_list_requires_authentication(tmp_path):
    with TestClient(create_app(Settings(data=tmp_path, api_token=TOKEN))) as client:
        response = client.get("/incidents", params={"source": "grafana"})
        assert response.status_code == 401
        response = client.get("/incidents", params={"source": "grafana"},
                              headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == 200 and response.json() == []
