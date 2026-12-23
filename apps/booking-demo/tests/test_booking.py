from fastapi.testclient import TestClient

from app.main import app


def test_successful_booking():
    response = TestClient(app).post("/bookings", json={"reference": "demo-ok"})
    assert response.status_code == 201
    assert response.json() == {"reference": "demo-ok", "status": "confirmed"}


def test_invalid_booking():
    assert TestClient(app).post("/bookings", json={"reference": ""}).status_code == 422
