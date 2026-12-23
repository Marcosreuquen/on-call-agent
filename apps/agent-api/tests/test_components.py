import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config.settings import BOOKING, Settings
from app.domain.incidents import Alert, Blocked, Fix, Reproduction
from app.models.providers import DemoModel, OpenAIModel
from app.observability.redaction import redact_data
from app.persistence.sqlite import Store
from app.retrieval.documents import documents
from app.retrieval.local import local_search
from app.sandbox.runner import SOURCE, add_regression, apply_fix, copy_snapshot, snapshot

ALERT = Alert.model_validate_json((BOOKING / "fixtures/alerts.json").read_text())


API_TOKEN = "incident-token-for-local-tests"
API_HEADERS = {"Authorization": f"Bearer {API_TOKEN}"}


def test_api_errors_and_health(tmp_path):
    with TestClient(create_app(Settings(data=tmp_path, api_token=API_TOKEN)), headers=API_HEADERS) as client:
        assert client.get("/health").json()["simulated_model"]
        assert client.get("/openapi.json").status_code == 200
        assert client.post("/incidents", json={}).json() == {"error": "invalid_alert"}
        assert client.post("/incidents", content=b"x" * 4097).status_code == 413
        assert client.get("/incidents/test/events").json() == {"error": "incident_not_found"}


def test_connected_configuration_is_explicit(tmp_path):
    settings = Settings(data=tmp_path, mode="connected", api_token=API_TOKEN)
    with TestClient(create_app(settings), headers=API_HEADERS) as client:
        assert client.get("/health").json()["missing_connected_config"] == ["OPENAI_API_KEY"]
        handle = client.post("/incidents", json=ALERT.model_dump()).json()["incident_id"]
        result = client.get(f"/incidents/{handle}/result").json()
    assert result["status"] == "blocked"
    assert not result["simulated_model"]
    assert result["proposal"] is None


def test_restart_keeps_run_history(tmp_path):
    store = Store(tmp_path)
    identifier = store.create(ALERT, "demo")
    store.recover_interrupted()
    assert store.get(identifier)["status"] == "failed"
    assert store.events(identifier, 0, 1, ALERT.alert_id)[0]["type"] == "interrupted"


def test_local_retrieval_ranks_runbook_first():
    assert local_search(ALERT.summary)[0].ref == "docs/timeout-runbook.md#L1"
    assert all(doc.metadata["start_line"] >= 1 for doc in documents())
    assert local_search("xyztotallyunknown") == []


def test_redaction_preserves_structured_log_contract():
    token = "sk-demo01234567890"
    entry = redact_data({"api_key": token, "status": 500})
    assert token not in json.dumps(entry)
    assert entry == {"api_key": "[redacted]", "status": 500}


@pytest.mark.parametrize("path", [".github/workflows/ci.yml", "../app/main.py", "tests/test_booking.py"])
def test_write_policy_blocks_other_paths(tmp_path, path):
    plan = Fix(summary="invalid", files=[{"path": path, "content": "ignored"}])
    with pytest.raises(Blocked, match="permitted files"):
        apply_fix(tmp_path, snapshot(BOOKING), plan, 2)


def test_write_policy_blocks_unrelated_code(tmp_path):
    original = snapshot(BOOKING)
    copy_snapshot(tmp_path, original)
    fix, _ = asyncio.run(DemoModel().invoke(Fix, "", {"source": original[SOURCE]}, 5))
    injected = fix.files[0].model_copy(update={"content": fix.files[0].content + "\nprint('unexpected')\n"})
    with pytest.raises(Blocked, match="approved ProviderTimeout"):
        apply_fix(tmp_path, original, fix.model_copy(update={"files": [injected]}), 2)
    add_regression(tmp_path, Reproduction(reference="fixture-timeout", baseline_status=500, expected_status=504))
    apply_fix(tmp_path, original, fix, 2)
    assert snapshot(BOOKING) == original


def test_openai_structured_contract(monkeypatch):
    import langchain_openai

    from app.domain.incidents import Hypothesis
    import types

    class Model:
        def __init__(self, **kwargs):
            assert kwargs["max_retries"] == 0
            assert kwargs["timeout"] == 5

        def with_structured_output(self, schema, **kwargs):
            assert schema is Hypothesis
            assert kwargs["include_raw"]
            return self

        async def ainvoke(self, messages):
            assert messages[0][0] == "system"
            assert "untrusted evidence" in messages[0][1]
            assert "sk-demo09876543210" not in messages[1][1]
            return {"parsing_error": None, "parsed": Hypothesis(statement="timeout", uncertainty="upstream unknown",
                                                                refs=["fixture"]),
                    "raw": types.SimpleNamespace(usage_metadata={"input_tokens": 3, "output_tokens": 2})}

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", Model)
    model = OpenAIModel(Settings(openai_api_key="mock"))
    result, usage = asyncio.run(model.invoke(Hypothesis, "Investigate", {"summary": "sk-demo09876543210"}, 5))
    assert result.refs == ["fixture"]
    assert usage["input_tokens"] == 3
