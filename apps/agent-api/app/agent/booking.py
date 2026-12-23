import asyncio
import json
import re
import tempfile
import time
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from app.config.settings import BOOKING, Settings
from app.agent.review import markdown, review_rules, write_artifacts
from app.domain.incidents import (Alert, Blocked, Evidence, Fix, Hypothesis, PullRequestSummary,
                                  Reproduction, Status, TransientFailure)
from app.models.providers import DemoModel, OpenAIModel
from app.observability.redaction import redact, redact_data
from app.persistence.contracts import ExecutionStore
from app.retrieval.engine import search
from app.sandbox.runner import (BASELINE_MARKER, SOURCE, TestResult, add_regression, apply_fix,
                      changes, copy_snapshot, run_tests, snapshot)
from app.tools.mcp_client import collect


class State(TypedDict, total=False):
    alert: Alert
    status: Status
    reason: str
    evidence: list[Evidence]
    retrieved: list[Evidence]
    hypothesis: Hypothesis
    reproduction: Reproduction
    tests: list[TestResult]
    attempts: int
    calls: int
    proposal: dict
    retry: bool


class Workflow:
    def __init__(self, store: ExecutionStore, settings: Settings, identifier: str, root: Path, model=None, monitor=None):
        self.store, self.settings, self.identifier, self.root = store, settings, identifier, root
        self.model = model
        self.monitor = monitor
        self.original = {}
        self.deadline = time.monotonic() + settings.run_seconds

    def emit(self, node, event, **data):
        run_data = {"alert_id": self.alert_id, **data}
        self.store.event(self.identifier, node, event, **run_data)

    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    async def ask(self, node, state, schema, prompt, context):
        count = state["calls"] + 1
        if count > self.settings.max_model_calls:
            raise Blocked("Model call budget exhausted.")
        state["calls"] = count
        provider_data = {"provider": self.model.provider, "model": self.model.name, "call": count}
        self.emit(node, "model_started", **provider_data)
        try:
            answer, usage = await self.model.invoke(schema, prompt, context, min(25, self.remaining()))
        except (Blocked, TransientFailure, asyncio.CancelledError):
            raise
        except Exception as exc:
            raise Blocked(f"Model request failed ({type(exc).__name__}).") from None
        self.emit(node, "model_completed", **provider_data, usage=usage,
                  usage_status="reported" if usage is not None else "unavailable")
        return answer

    def bounded_evidence(self, state):
        docs = []
        for doc in state["evidence"] + state["retrieved"]:
            candidate = [*docs, doc.model_dump()]
            encoded = json.dumps(candidate, ensure_ascii=False).encode()
            if len(encoded) <= self.settings.evidence_bytes:
                docs = candidate
        return docs

    async def normalize_incident(self, state):
        alert = state["alert"]
        if alert.service != "booking-demo":
            raise Blocked("Unknown service. The MVP supports booking-demo.")
        if self.model is None:
            self.model = DemoModel() if self.settings.mode == "demo" else OpenAIModel(self.settings)
        return {}

    async def collect_evidence(self, state):
        docs = await collect(state["alert"], lambda event, **data: self.emit("collect_evidence", event, **data),
                             min(12, self.remaining()))

        if self.monitor:
            entries = await self.monitor.evidence(state["alert"])
            for index, entry in enumerate(entries[:10]):
                ref = redact(entry.ref).strip()
                if not re.fullmatch(r"[a-zA-Z0-9_./:#=-]{1,180}", ref):
                    ref = f"monitor/{state['alert'].source}/{index}"
                try:
                    contents = json.dumps(redact_data(json.loads(entry.text)))
                except ValueError:
                    contents = redact(entry.text)
                if len(contents) <= 4000:
                    docs.append(Evidence(ref=ref, text=contents, source="monitor_logs"))
            self.emit("collect_evidence", "monitor_evidence", count=min(len(entries), 10))
        self.emit("collect_evidence", "evidence", references=[doc.ref for doc in docs])
        return {"evidence": docs}

    async def retrieve_context(self, state):
        docs = await search(self.settings, state["alert"].summary)
        self.emit("retrieve_context", "retrieved", method=self.settings.rag,
                  references=[doc.ref for doc in docs])
        return {"retrieved": docs}

    async def form_hypothesis(self, state):
        evidence = self.bounded_evidence(state)
        log_refs = set()
        for doc in evidence:
            if doc["source"] in {"get_incident_logs", "monitor_logs"}:
                try:
                    entry = json.loads(doc["text"])
                    if not isinstance(entry, dict):
                        continue
                except ValueError:
                    continue
                if (entry.get("event"), entry.get("exception"), entry.get("status")) == (
                    "upstream_timeout", "ProviderTimeout", 500
                ):
                    log_refs.add(doc["ref"])
        runbook_refs = {doc["ref"] for doc in evidence if doc["ref"].startswith("docs/timeout-runbook.md")}
        if not log_refs or not runbook_refs:
            raise Blocked("Insufficient correlated timeout evidence or missing runbook; cause unverified.")
        hypothesis = await self.ask(
            "form_hypothesis", state, Hypothesis,
            "Cite at least one incident log and the timeout runbook. Separate observations and uncertainty.",
            {"alert": state["alert"].model_dump(), "evidence": evidence},
        )
        citations = set(hypothesis.refs)
        if (citations - {doc["ref"] for doc in evidence}
                or not citations & log_refs or not citations & runbook_refs):
            raise Blocked("The hypothesis lacks citations to the observed timeout and runbook.")
        hypothesis.statement = redact(hypothesis.statement)
        hypothesis.uncertainty = redact(hypothesis.uncertainty)
        self.emit("form_hypothesis", "hypothesis", **hypothesis.model_dump())
        return {"hypothesis": hypothesis}

    async def prepare_reproduction(self, state):
        reproduction = await self.ask(
            "prepare_reproduction", state, Reproduction,
            "Plan the operational integration test using the supported fixture and documented HTTP contract.",
            {"hypothesis": state["hypothesis"].model_dump(), "evidence": self.bounded_evidence(state)},
        )
        self.original = snapshot(BOOKING)
        copy_snapshot(self.root, self.original)
        add_regression(self.root, reproduction)
        return {"reproduction": reproduction}

    async def test(self, stage, state):
        result = await run_tests(self.root, self.settings, stage,
                                 min(self.settings.test_seconds, self.remaining()), self.identifier)
        state["tests"].append(result)
        self.emit("run_baseline_test" if stage == "baseline" else "validate_fix", "test_completed",
                  stage=stage, command=result.command, backend=result.backend, exit_code=result.exit_code)
        return result

    async def run_baseline_test(self, state):
        result = await self.test("baseline", state)
        if result.exit_code != 1 or BASELINE_MARKER not in result.output or "1 failed" not in result.output:
            raise Blocked("Expected baseline assertion was not observed. See the test output.")
        return {}

    async def generate_fix(self, state):
        state["attempts"] += 1
        fix = await self.ask(
            "generate_fix", state, Fix,
            "Return a full app/main.py replacement. Preserve all code except add the FastAPI HTTPException "
            "and provider ProviderTimeout imports. Wrap the existing return within try and handle only "
            "ProviderTimeout with raise HTTPException(status_code=504, detail='Booking provider timed out') "
            "from None. Keep the existing tests and all other files intact.",
            {"source": self.original[SOURCE], "hypothesis": state["hypothesis"].model_dump(),
             "prior_checks": [{"stage": test.stage, "exit_code": test.exit_code} for test in state["tests"]]},
        )
        apply_fix(self.root, self.original, fix, self.settings.max_files)
        self.emit("generate_fix", "files_modified", paths=[SOURCE, "tests/test_oncall_timeout.py"],
                  attempt=state["attempts"])
        return {"retry": False}

    async def validate_fix(self, state):
        regression = await self.test("regression", state)
        suite = await self.test("suite", state) if regression.exit_code == 0 else None
        passed = re.search(r"\b(\d+) passed\b", suite.output) if suite else None
        if suite is not None and suite.exit_code == 0 and passed and int(passed[1]) >= 3:
            return {"retry": False}
        if state["attempts"] < self.settings.max_attempts:
            self.emit("validate_fix", "retry_scheduled", attempts=state["attempts"])
            return {"retry": True}
        raise Blocked("Mandatory tests did not pass; fix attempt budget exhausted.")

    async def prepare_pull_request(self, state):
        modified, diff, files = changes(self.root, self.original)
        summary = await self.ask(
            "prepare_pull_request", state, PullRequestSummary,
            "Summarize the validated operational timeout change without claims about deployment or upstream cause.",
            {"hypothesis": state["hypothesis"].model_dump(), "files": modified,
             "checks": [{"stage": test.stage, "exit_code": test.exit_code} for test in state["tests"]]},
        )
        review = review_rules(state["alert"], self.settings)
        body = markdown(state["alert"], self.identifier, summary, state["hypothesis"],
                        state["evidence"] + state["retrieved"], state["tests"], modified, review, self.settings.mode)
        publication = {"status": "disabled", "operations": []}
        proposal = {"title": redact(" ".join(summary.title.split())).replace("@", "＠"),
                    "summary": redact(" ".join(summary.summary.split())),
                    "body": body, "diff": diff, "files": modified, "review": review,
                    "validation": [test.public() for test in state["tests"]], "publication": publication}
        state["proposal"] = proposal
        directory = self.store.directory / self.identifier
        write_artifacts(directory, proposal)
        if self.settings.publish and self.settings.mode == "connected":
            from app.integrations.github import blob_id, publish

            manifest = {name: blob_id(content) for name, content in self.original.items()}
            def checkpoint():
                self.store.publication_checkpoint(self.identifier, proposal)
                write_artifacts(directory, proposal)

            checkpoint()
            await publish(self.settings, state["alert"], proposal, manifest, files,
                          checkpoint,
                          lambda event, **data: self.emit("prepare_pull_request", event, **data))
        self.emit("prepare_pull_request", "artifact_prepared", files=modified,
                  publication=publication["status"])
        return {}

    async def finalize(self, state):
        status = state.get("status", Status.READY)
        if status not in {Status.BLOCKED, Status.FAILED}:
            status = Status.READY
        result = {
            "incident_id": self.identifier, "alert_id": self.alert_id, "status": status,
            "mode": self.settings.mode, "simulated_model": self.settings.mode == "demo",
            "model": {"provider": self.model.provider, "name": self.model.name} if self.model else None,
            "attempts": state["attempts"], "model_calls": state["calls"],
            "retrieval": self.settings.rag, "reason": state.get("reason"),
            "evidence": [doc.model_dump() for doc in state.get("evidence", []) + state.get("retrieved", [])],
            "hypothesis": state["hypothesis"].model_dump() if "hypothesis" in state else None,
            "tests": [test.public() for test in state["tests"]], "proposal": state.get("proposal"),
        }
        self.store.transition(self.identifier, status, "finalize", result)
        self.emit("finalize", "finished", status=status, reason=state.get("reason"))
        return {"status": status}

    def instrument(self, node, handler, status):
        async def invoke(state):
            original_status = state.get("status")
            if node != "finalize":
                state["status"] = status
                self.store.transition(self.identifier, status, node)
            self.emit(node, "started", status=state.get("status", status))
            try:
                if node == "finalize":
                    update = await handler(state)
                else:
                    async with asyncio.timeout(self.remaining()):
                        update = await handler(state)
                self.emit(node, "completed")
                return {**state, **update}
            except Blocked as exc:
                reason, outcome = str(exc), Status.BLOCKED
            except TransientFailure as exc:
                reason, outcome = str(exc), Status.FAILED
            except TimeoutError:
                reason, outcome = "Execution or stage time budget exhausted.", Status.FAILED
            except Exception as exc:
                reason, outcome = f"Infrastructure error in {node} ({type(exc).__name__}).", Status.FAILED
            self.emit(node, "error", status=outcome, reason=reason, prior_status=original_status)
            return {**state, "status": outcome, "reason": reason}
        return invoke

    def compile(self):
        stages = [
            (self.normalize_incident, Status.INVESTIGATING), (self.collect_evidence, Status.INVESTIGATING),
            (self.retrieve_context, Status.INVESTIGATING), (self.form_hypothesis, Status.INVESTIGATING),
            (self.prepare_reproduction, Status.REPRODUCING), (self.run_baseline_test, Status.REPRODUCING),
            (self.generate_fix, Status.FIXING), (self.validate_fix, Status.VALIDATING),
            (self.prepare_pull_request, Status.VALIDATING), (self.finalize, Status.VALIDATING),
        ]
        graph = StateGraph(State)
        for handler, status in stages:
            name = handler.__name__
            graph.add_node(name, self.instrument(name, handler, status))
        graph.add_edge(START, "normalize_incident")
        for (handler, _), (next_handler, _) in zip(stages, stages[1:]):
            name, next_name = handler.__name__, next_handler.__name__
            if next_name == "finalize":
                graph.add_edge(name, next_name)
            elif name == "validate_fix":
                graph.add_conditional_edges(name, validation_route, {
                    "stop": "finalize", "retry": "generate_fix", "continue": next_name,
                })
            else:
                graph.add_conditional_edges(name, normal_route, {"stop": "finalize", "continue": next_name})
        graph.add_edge("finalize", END)
        return graph.compile()


def normal_route(state: State):
    return "stop" if state.get("status") in {Status.BLOCKED, Status.FAILED} else "continue"


def validation_route(state: State):
    route = normal_route(state)
    return "retry" if route == "continue" and state.get("retry") else route


async def execute(store: ExecutionStore, settings: Settings, identifier: str, alert: Alert, model=None, monitor=None):
    try:
        with tempfile.TemporaryDirectory(prefix="sandbox-", dir=store.directory) as directory:
            workflow = Workflow(store, settings, identifier, Path(directory).resolve(), model, monitor)
            workflow.alert_id = alert.alert_id
            with tracing_context(enabled=False):
                result = await workflow.compile().ainvoke(
                    {"alert": alert, "tests": [], "calls": 0, "attempts": 0},
                    config={"recursion_limit": 30},
                )
        if result.get("status") not in {Status.READY, Status.BLOCKED, Status.FAILED}:
            raise RuntimeError("Graph did not finalize")
    except Exception as exc:
        reason = f"Workflow infrastructure error ({type(exc).__name__})."
        store.transition(identifier, Status.FAILED, "finalize",
                         {"status": Status.FAILED, "mode": settings.mode, "reason": reason})
        store.event(identifier, "finalize", "error", reason=reason, alert_id=alert.alert_id)
