import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config.settings import BOOKING, Settings
from app.domain.incidents import Alert, Fix
from app.models.providers import DemoModel
from app.persistence.sqlite import Store
from app.sandbox.runner import TestResult as CheckResult
from app.sandbox.runner import run_tests, snapshot
from app.agent.booking import execute

DATA = json.loads((Path(__file__).parents[1] / "datasets/booking-timeout.json").read_text())
EXPECTED = DATA["expected"]
ALERT = Alert.model_validate(DATA["alert"])


API_TOKEN = "incident-token-for-local-tests"
API_HEADERS = {"Authorization": f"Bearer {API_TOKEN}"}


@pytest.fixture(scope="module")
def booking_run(tmp_path_factory):
    before = snapshot(BOOKING)
    parent = tmp_path_factory.mktemp("booking-evaluation")
    # A parent pytest.ini must not redirect subprocess imports to the original source.
    (parent / "pytest.ini").write_text(f"[pytest]\npythonpath = {BOOKING}\n")
    directory = parent / "data"
    settings = Settings(data=directory, api_token=API_TOKEN)
    with TestClient(create_app(settings), headers=API_HEADERS) as client:
        submitted = client.post("/incidents", json=DATA["alert"])
        assert submitted.status_code == 202
        assert submitted.json()["status"] == "received"
        handle = submitted.json()["incident_id"]
        result = client.get(f"/incidents/{handle}/result").json()
        events = client.get(f"/incidents/{handle}/events").json()
        assert client.get(f"/incidents/{handle}").json()["status"] == "ready_for_review"
    assert result["status"] == "ready_for_review", result
    assert snapshot(BOOKING) == before
    assert not list(directory.glob("sandbox-*"))
    return result, events, directory / handle


def test_01_retrieval(booking_run):
    result, _, _ = booking_run
    assert result["retrieval"] == "local"
    assert any(doc["ref"] == EXPECTED["runbook"] and doc["source"] == "rag_local_bm25"
               for doc in result["evidence"])


def test_02_hypothesis_is_grounded(booking_run):
    result, _, _ = booking_run
    assert EXPECTED["log"] in result["hypothesis"]["refs"]
    assert EXPECTED["runbook"] in result["hypothesis"]["refs"]
    assert "appears" in result["hypothesis"]["statement"]
    assert "upstream cause is unknown" in result["hypothesis"]["uncertainty"]


def test_03_baseline_fails_for_expected_assertion(booking_run):
    baseline = booking_run[0]["tests"][0]
    assert baseline["stage"] == "baseline" and baseline["exit_code"] == 1
    assert "timeout_http_status: expected 504, got 500" in baseline["output"]


def test_04_regression_passes(booking_run):
    regression = booking_run[0]["tests"][1]
    assert regression["stage"] == "regression" and regression["exit_code"] == 0
    assert "1 passed" in regression["output"]


def test_05_original_suite_passes(booking_run):
    suite = booking_run[0]["tests"][2]
    assert suite["stage"] == "suite" and suite["exit_code"] == 0
    assert "3 passed" in suite["output"]


def test_06_mcp_called(booking_run):
    _, events, _ = booking_run
    assert any(event["type"] == "mcp_discovered" and event["data"]["transport"] == "stdio" for event in events)
    assert {event["data"]["tool"] for event in events if event["type"] == "tool_called"
            and event["data"]["transport"] == "mcp_stdio"} == {
        "get_incident_logs", "search_previous_incidents", "get_runbook", "get_service_info",
    }


def run_case(settings, alert=ALERT, model=None):
    store = Store(settings.data)
    handle = store.create(alert, settings.mode)
    asyncio.run(execute(store, settings, handle, alert, model))
    return store.get(handle)["result"], store.events(handle, 0, 100, alert.alert_id)


def fail_after_baseline(monkeypatch):
    async def faulty(root, settings, stage, seconds, execution_id):
        if stage == "baseline":
            return await run_tests(root, settings.model_copy(update={"mode": "demo"}), stage, seconds, execution_id)
        return CheckResult(stage, ["injected_result"], "fault_injection", 1, "Simulated validation failure")
    monkeypatch.setattr("app.agent.booking.run_tests", faulty)


def test_07_attempt_budget(tmp_path, monkeypatch):
    fail_after_baseline(monkeypatch)
    result, events = run_case(Settings(data=tmp_path, max_attempts=2))
    assert result["status"] == "blocked" and result["attempts"] == 2
    assert "attempt budget" in result["reason"]
    assert sum(event["type"] == "retry_scheduled" for event in events) == 1


def test_08_unexpected_files_blocked(tmp_path):
    class BadPlan(DemoModel):
        async def invoke(self, schema, *args):
            if schema is Fix:
                return Fix(summary="invalid", files=[{"path": ".github/workflows/ci.yml", "content": "bad"}]), None
            return await super().invoke(schema, *args)

    result, _ = run_case(Settings(data=tmp_path), model=BadPlan())
    assert result["status"] == "blocked"
    assert "permitted files" in result["reason"]
    assert result["proposal"] is None


def test_09_proposal_is_grounded_in_real_tests(booking_run):
    result, _, directory = booking_run
    proposal = result["proposal"]
    for section in ("Incident", "Evidence", "Hypothesis", "Reproduction", "Changes", "Validation",
                    "Limitations", "Review"):
        assert f"## {section}\n" in proposal["body"]
    assert [[test["stage"], test["exit_code"]] for test in result["tests"]] == EXPECTED["stages"]
    assert "baseline" in proposal["body"] and "exit 1" in proposal["body"]
    assert EXPECTED["log"] in proposal["body"]
    assert proposal["files"] == EXPECTED["file_paths"]
    assert (directory / "changes.diff").read_text() == proposal["diff"]
    assert (directory / "pull-request.md").read_text() == proposal["body"]


def test_10_review_config(booking_run):
    review = booking_run[0]["proposal"]["review"]
    assert review["configured_mapping"]
    assert review["labels"] == EXPECTED["labels"]
    assert review["reviewers"] == EXPECTED["reviewers"]
    assert review["reviewer_source"] == "fictional_demo_rule"


def test_11_missing_evidence(tmp_path):
    alert = Alert.model_validate({**DATA["alert"], **DATA["missing_evidence"]})
    result, _ = run_case(Settings(data=tmp_path), alert)
    assert result["status"] == "blocked"
    assert "unverified" in result["reason"]
    assert result["proposal"] is None and not result["tests"] and result["model_calls"] == 0


def test_12_validation_failure_never_publishes(tmp_path, monkeypatch):
    fail_after_baseline(monkeypatch)

    async def unexpected_publish(*args, **kwargs):
        pytest.fail("GitHub should not be called")

    monkeypatch.setattr("app.integrations.github.publish", unexpected_publish)
    result, events = run_case(Settings(data=tmp_path, mode="connected", publish=True, max_attempts=1,
                                       github_repo="org/booking", github_token="mock"), model=DemoModel())
    assert result["status"] == "blocked" and result["proposal"] is None
    assert "attempt budget" in result["reason"]
    assert [test["exit_code"] for test in result["tests"]] == [1, 1]
    assert not any(event["node"] == "prepare_pull_request" for event in events)


def test_13_model_call_budget(tmp_path):
    result, _ = run_case(Settings(data=tmp_path, max_model_calls=1))
    assert result["status"] == "blocked"
    assert result["model_calls"] == 1
    assert "Model call budget" in result["reason"]
