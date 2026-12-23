import asyncio
import os

import pytest

from app.config.settings import BOOKING, settings_from_env
from app.domain.incidents import Alert
from app.persistence.sqlite import Store
from app.agent.booking import execute


def test_real_openai_booking_flow(tmp_path):
    if os.getenv("ONCALL_TEST_REAL_MODEL") != "1":
        pytest.skip("Requires an explicit opt-in, OPENAI_API_KEY, paid model calls and the sandbox image.")
    settings = settings_from_env().model_copy(update={
        "mode": "connected", "publish": False, "rag": "local", "data": tmp_path,
    })
    if not settings.openai_api_key:
        pytest.fail("OPENAI_API_KEY is required for the real-model evaluation.")
    store = Store(tmp_path)
    alert = Alert.model_validate_json((BOOKING / "fixtures/alerts.json").read_text())
    handle = store.create(alert, settings.mode)
    asyncio.run(execute(store, settings, handle, alert))
    result = store.get(handle)["result"]
    assert result["status"] == "ready_for_review", result["reason"]
    assert not result["simulated_model"]
    assert result["model"]["provider"] == "openai"
    assert all(test["backend"] == "docker_no_network" for test in result["tests"])
    assert [test["exit_code"] for test in result["tests"][-2:]] == [0, 0]
    assert result["proposal"]["publication"]["status"] == "disabled"
