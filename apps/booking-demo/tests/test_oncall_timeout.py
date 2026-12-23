from fastapi.testclient import TestClient

from app.main import app


def test_provider_timeout_returns_public_error():
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/bookings", json={"reference": 'fixture-timeout'})
    assert response.status_code == 504, (
        f"timeout_http_status: expected 504, got {response.status_code}"
    )
    assert response.json() == {"detail": 'Booking provider timed out'}
