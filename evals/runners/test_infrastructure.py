import asyncio
import os

import pytest
from pydantic import SecretStr

from app.config.settings import BOOKING, Settings
from app.domain.incidents import Alert
from app.models.providers import DemoModel
from app.persistence.sqlite import Store
from app.retrieval.engine import index, search
from app.agent.booking import execute


@pytest.mark.infra
def test_docker_connected_runner(tmp_path):
    if os.getenv("ONCALL_TEST_DOCKER") != "1":
        pytest.skip("Set ONCALL_TEST_DOCKER=1 after building the sandbox image.")
    settings = Settings(data=tmp_path, mode="connected")
    alert = Alert.model_validate_json((BOOKING / "fixtures/alerts.json").read_text())
    store = Store(tmp_path)
    handle = store.create(alert, settings.mode)
    asyncio.run(execute(store, settings, handle, alert, model=DemoModel()))
    result = store.get(handle)["result"]
    assert result["status"] == "ready_for_review", result
    assert {test["backend"] for test in result["tests"]} == {"docker_no_network"}
    assert [test["exit_code"] for test in result["tests"]] == [1, 0, 0]
    assert not list(tmp_path.glob("sandbox-*"))


class FixtureEmbeddings:
    """Synthetic vectors exercise pgvector SQL without an external embedding API."""

    def vector(self, text):
        return ([1.0, 0.0] if "timeout" in text.lower() else [0.0, 1.0]) + [0.0] * 1534

    async def aembed_documents(self, texts):
        return [self.vector(text) for text in texts]

    async def aembed_query(self, query):
        if query == "ProviderTimeout":
            # Orthogonal to all indexed documents. Only FTS can retrieve a result.
            return [0.0, 0.0, 1.0] + [0.0] * 1533
        return self.vector(query)


@pytest.mark.infra
def test_postgres_vector_store():
    dsn = os.environ.get("ONCALL_TEST_DSN")
    if not dsn:
        pytest.skip("Set ONCALL_TEST_DSN to a disposable pgvector database.")
    settings = Settings(rag="pgvector", dsn=SecretStr(dsn), embedding_model="infra-eval-synthetic")
    provider = FixtureEmbeddings()

    async def verify():
        assert await index(settings, provider) == 4
        assert await index(settings, provider) == 4
        matches = await search(settings, "timeout", provider)
        assert any(item.ref == "docs/timeout-runbook.md#L1" for item in matches)
        assert {item.source for item in matches} == {"rag_pgvector_hybrid"}
        rescued = await search(settings, "ProviderTimeout", provider)
        assert any(item.ref == "docs/timeout-runbook.md#L1" for item in rescued)

    asyncio.run(verify())


@pytest.mark.infra
def test_postgres_state_is_shared_and_deduplicated(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4

    from app.persistence.postgres import PostgresStore

    dsn = os.environ.get("ONCALL_TEST_DSN")
    if not dsn:
        pytest.skip("Set ONCALL_TEST_DSN to a disposable pgvector database.")
    settings = Settings(store="postgres", dsn=SecretStr(dsn), data=tmp_path)
    alert = Alert.model_validate_json((BOOKING / "fixtures/alerts.json").read_text())
    first, second = PostgresStore(settings), PostgresStore(settings)
    key = f"infra:{uuid4()}"
    try:
        with ThreadPoolExecutor(2) as executor:
            submissions = list(executor.map(lambda store: store.reserve(alert, "demo", key), [first, second]))
        assert submissions[0][0] == submissions[1][0]
        assert sorted(created for _, created in submissions) == [False, True]
        identifier = submissions[0][0]
        assert identifier
        asyncio.run(execute(first, settings, identifier, alert))
        result = second.get(identifier)["result"]
        assert result["status"] == "ready_for_review", result
        assert len(second.events(identifier, 0, 100, alert.alert_id)) > 15
        with first.pool.connection() as db:
            db.execute("DELETE FROM oncall_runs WHERE id=%s", (identifier,))
    finally:
        first.close()
        second.close()
