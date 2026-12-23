import asyncio
import os
import selectors
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.api.main import create_app
from app.config.settings import BOOKING, ROOT, Settings
from app.domain.incidents import Alert, Status
from app.persistence.postgres import PostgresStore
from app.persistence.queue import LeaseLost, PostgresQueue
from app.workers.main import Worker

pytestmark = pytest.mark.infra
TOKEN = "standalone-api-contract-test-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
ALERT = Alert.model_validate_json((BOOKING / "fixtures/alerts.json").read_text())
PAYLOAD = {"kind": "operational", "rag": "local"}


@pytest.fixture
def postgres_settings(tmp_path):
    base = os.getenv("ONCALL_TEST_DSN")
    if not base:
        pytest.skip("Set ONCALL_TEST_DSN to a disposable PostgreSQL instance.")
    schema = sql.Identifier(f"oncall_test_{uuid4().hex}")
    with psycopg.connect(base, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        dsn = make_conninfo(base, options=f"-c search_path={schema.as_string()},public")
        try:
            yield Settings(store="postgres", dsn=dsn, data=tmp_path, api_token=TOKEN,
                           queue_max_attempts=2, queue_retry_seconds=1, queue_lease_seconds=5,
                           queue_poll_seconds=0.05)
        finally:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


@pytest.fixture
def backend(postgres_settings):
    store = PostgresStore(postgres_settings)
    try:
        yield store
    finally:
        store.close()


def queued(store):
    identifier, created = store.reserve(ALERT, "demo", job=PAYLOAD)
    assert identifier and created
    return identifier


def failed(identifier):
    return {"status": Status.FAILED, "mode": "demo", "incident_id": identifier,
            "alert_id": ALERT.alert_id, "reason": "Injected infrastructure failure."}


def schedule_now(store, identifier):
    with store.pool.connection() as connection:
        connection.execute("UPDATE oncall_jobs SET available_at=clock_timestamp() WHERE run_id=%s", (identifier,))


def expire_now(store, identifier):
    with store.pool.connection() as connection:
        connection.execute("UPDATE oncall_jobs SET lease_until=clock_timestamp() - interval '1 second' WHERE run_id=%s",
                           (identifier,))


def test_jobs_survive_api_restart_and_dispatch_both_flows(postgres_settings, backend):
    with TestClient(create_app(postgres_settings), headers=HEADERS) as client:
        booking = client.post("/incidents", json=ALERT.model_dump())
        scan = client.post("/dependency-scans", json={"target": "osv-demo"})
        assert [booking.status_code, scan.status_code] == [202, 202]
        handles = [response.json()["incident_id"] for response in (booking, scan)]
    with backend.pool.connection() as connection:
        connection.execute("UPDATE oncall_runs SET expires_at=now() - interval '10 minutes' WHERE id = ANY(%s)",
                           (handles,))
    with TestClient(create_app(postgres_settings), headers=HEADERS) as client:
        for handle in handles:
            pending = client.get(f"/incidents/{handle}/result").json()
            assert pending["status"] == "received" and pending["queue"]["state"] == "queued"
        worker = Worker(backend, postgres_settings)
        assert asyncio.run(worker.process_one())
        assert asyncio.run(worker.process_one())
        assert not asyncio.run(worker.process_one())
        results = [client.get(f"/incidents/{handle}/result").json() for handle in handles]
    assert all(result["status"] == "ready_for_review" and result["queue_attempt"] == 1 for result in results)
    assert [test["exit_code"] for test in results[0]["tests"]] == [1, 0, 0]
    assert results[1]["pins_scanned"] == 3
    assert all(backend.get(handle)["queue"]["state"] == "done" for handle in handles)


def test_concurrent_claims_fencing_and_backoff(backend, postgres_settings):
    handle = queued(backend)
    first_queue = PostgresQueue(backend, postgres_settings.queue_lease_seconds)
    second_store = PostgresStore(postgres_settings)
    try:
        second_queue = PostgresQueue(second_store, postgres_settings.queue_lease_seconds)
        with ThreadPoolExecutor(2) as executor:
            claims = list(executor.map(lambda queue: queue.claim(), (first_queue, second_queue)))
        assert sum(claim is not None for claim in claims) == 1
        stale = next(claim for claim in claims if claim is not None)
        assert stale.identifier == handle
        expire_now(backend, handle)
        second_queue.recover()
        assert second_queue.claim() is None
        schedule_now(backend, handle)
        current = second_queue.claim()
        assert current.attempt == 2
        with pytest.raises(LeaseLost):
            first_queue.heartbeat(stale)
        with pytest.raises(LeaseLost):
            first_queue.finish(stale, failed(handle))
        with pytest.raises(LeaseLost):
            first_queue.event(stale, "old", "late", {})
        second_queue.finish(current, failed(handle))
        state = backend.get(handle)
        assert state["queue"]["state"] == "dead"
        assert state["status"] == "failed"
        events = backend.events(handle, 0, 100, ALERT.alert_id)
        assert [event["data"]["delay_seconds"] for event in events if event["type"] == "retry_scheduled"] == [1]
        assert events[-1]["type"] == "exhausted"
    finally:
        second_store.close()


def test_only_transient_failed_attempts_are_retried(backend, postgres_settings):
    handle = queued(backend)
    runs = []

    async def handler(attempt, job, settings, monitors):
        runs.append(job.attempt)
        if job.attempt == 1:
            raise RuntimeError("Fixture failure.")
        attempt.transition(job.identifier, Status.BLOCKED, "finalize",
                           {"status": Status.BLOCKED, "reason": "Insufficient evidence."})

    worker = Worker(backend, postgres_settings, handler=handler)
    assert asyncio.run(worker.process_one())
    assert backend.get(handle)["queue"]["state"] == "queued"
    schedule_now(backend, handle)
    assert asyncio.run(worker.process_one())
    assert not asyncio.run(worker.process_one())
    assert runs == [1, 2]
    assert backend.get(handle)["queue"]["state"] == "done"
    assert backend.get(handle)["result"]["status"] == "blocked"


def test_worker_kill_recovers_job_without_resubmission(backend, postgres_settings):
    handle = queued(backend)
    script = """
import asyncio
from app.config.settings import settings_from_env
from app.persistence.postgres import PostgresStore
from app.workers.main import Worker

async def interrupted(attempt, job, settings, monitors):
    print(job.identifier, flush=True)
    await asyncio.Event().wait()

settings = settings_from_env()
store = PostgresStore(settings)
asyncio.run(Worker(store, settings, handler=interrupted).process_one())
"""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "apps/agent-api"), "ONCALL_STORE": "postgres",
           "ONCALL_DSN": postgres_settings.dsn.get_secret_value(), "ONCALL_DSN_FILE": "",
           "ONCALL_DB_PASSWORD_FILE": "", "ONCALL_DATA": str(postgres_settings.data),
           "ONCALL_QUEUE_LEASE_SECONDS": "5"}
    with subprocess.Popen([sys.executable, "-c", script], cwd=ROOT, env=env,
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                assert selector.select(10), "Child did not claim the job."
            assert child.stdout.readline().strip() == handle
            assert backend.get(handle)["queue"]["state"] == "running"
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)

    async def recover():
        replacement = Worker(backend, postgres_settings)
        async with asyncio.timeout(17):
            while not await replacement.process_one():
                await asyncio.sleep(0.15)

    asyncio.run(recover())
    result = backend.get(handle)["result"]
    assert result["status"] == "ready_for_review" and result["queue_attempt"] == 2
    types = [event["type"] for event in backend.events(handle, 0, 100, ALERT.alert_id)]
    assert "lease_expired" in types and "retry_scheduled" in types and "acknowledged" in types


def test_publication_checkpoint_blocks_automatic_replay(backend, postgres_settings):
    handle = queued(backend)
    queue = PostgresQueue(backend, postgres_settings.queue_lease_seconds)
    job = queue.claim()
    proposal = {"publication": {"status": "in_progress", "branch": "oncall/fixture", "operations": []}}
    queue.publication_checkpoint(job, proposal)
    expire_now(backend, handle)
    queue.recover()
    assert queue.claim() is None
    run = backend.get(handle)
    assert run["queue"]["state"] == "dead"
    assert run["queue"]["attempts"] == 1
    assert run["result"]["status"] == "failed"
    assert run["result"]["proposal"] == proposal
    assert "Reconcile" in run["result"]["reason"]


def test_heartbeat_renews_only_current_lease(backend, postgres_settings):
    handle = queued(backend)
    queue = PostgresQueue(backend, postgres_settings.queue_lease_seconds)
    job = queue.claim()
    with backend.pool.connection() as connection:
        before = connection.execute("UPDATE oncall_jobs SET lease_until=clock_timestamp() + interval '2 seconds'"
                                    " WHERE run_id=%s RETURNING lease_until", (handle,)).fetchone()["lease_until"]
    queue.heartbeat(job)
    with backend.pool.connection() as connection:
        after = connection.execute("SELECT lease_until FROM oncall_jobs WHERE run_id=%s",
                                   (handle,)).fetchone()["lease_until"]
    assert after > before


def test_webhook_is_enqueued_and_deduplicated(postgres_settings, backend):
    settings = postgres_settings.model_copy(
        update={"webhook_token": Settings(webhook_token="distinct-monitor-token").webhook_token},
    )
    notification = {"alert_id": ALERT.alert_id, "status": "Triggered", "service": ALERT.service,
                    "severity": "P2", "summary": ALERT.summary}
    with TestClient(create_app(settings), headers={"Authorization": "Bearer distinct-monitor-token"}) as client:
        first = client.post("/webhooks/datadog", json=notification).json()["accepted"][0]
        duplicate = client.post("/webhooks/datadog", json=notification).json()["accepted"][0]
        assert duplicate["duplicate"] and duplicate["incident_id"] == first["incident_id"]
        assert backend.get(first["incident_id"])["queue"]["state"] == "queued"
    assert asyncio.run(Worker(backend, postgres_settings).process_one())
    assert backend.get(first["incident_id"])["result"]["status"] == "ready_for_review"


def test_successful_draft_enqueues_and_delivers_outside_workflow(backend, postgres_settings, monkeypatch):
    from app.integrations.notifications import Delivery
    from app.persistence.outbox import Outbox

    target = "https://github.com/owner/repo/pull/7"
    calls = []

    class Destination:
        channel, destination = "webhook", "test-destination"

        async def send(self, payload):
            calls.append(payload)
            # The terminal run and notification must be committed before external delivery.
            assert backend.get(payload["incident_id"])["status"] == "ready_for_review"
            return Delivery("sent", http_status=200)

    async def handler(attempt, job, settings, monitors):
        attempt.transition(job.identifier, Status.READY, "finalize", {
            "status": Status.READY, "proposal": {"summary": "Handle timeout with 504",
                "publication": {"url": target, "draft": True, "status": "draft_opened"}},
        })

    monkeypatch.setattr("app.workers.main.configured_notifier", lambda settings: Destination())
    settings = postgres_settings.model_copy(update={"github_repo": "owner/repo"})
    worker = Worker(backend, settings, handler=handler)
    for _ in range(2):
        identifier, created = backend.reserve(ALERT, "connected", job=PAYLOAD)
        assert created and asyncio.run(worker.process_one())
        assert backend.get(identifier)["status"] == "ready_for_review"
    assert len(calls) == 1
    assert calls[0]["pr_url"] == target and calls[0]["fix"] == "Handle timeout with 504"
    assert Outbox(backend.pool, "test-destination").claim() is None
    events = backend.events(calls[0]["incident_id"], 0, 100, ALERT.alert_id)
    assert [event["type"] for event in events if event["node"] == "notification"] == ["queued", "sent"]


def test_uncertain_delivery_is_not_resent_after_worker_loss(backend, postgres_settings):
    from app.integrations.notifications import Delivery
    from app.persistence.outbox import Outbox, enqueue

    handle = queued(backend)
    outbox = Outbox(backend.pool, "test-destination")
    payload = {"incident_id": handle, "pr_url": "https://github.com/owner/repo/pull/8"}
    with backend.pool.connection() as connection:
        enqueue(connection, "test-destination", payload)
    message = outbox.claim()
    assert message is not None and outbox.claim() is None
    assert outbox.finish(message, Delivery("retry", "Rate limited.", 429, 12))
    assert outbox.claim() is None
    with backend.pool.connection() as connection:
        connection.execute("UPDATE oncall_notifications SET available_at=clock_timestamp() WHERE run_id=%s", (handle,))
    message = outbox.claim()
    assert message["attempts"] == 2
    with backend.pool.connection() as connection:
        connection.execute("""UPDATE oncall_notifications SET lease_until=clock_timestamp() - interval '1 second'
                              WHERE run_id=%s""", (handle,))
    assert outbox.claim() is None
    assert not outbox.finish(message, Delivery("sent", http_status=200))
    events = backend.events(handle, 0, 100, ALERT.alert_id)
    assert [event["type"] for event in events if event["node"] == "notification"] == [
        "queued", "retry_scheduled", "unconfirmed",
    ]
