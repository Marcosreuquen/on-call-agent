import asyncio
import json
from pathlib import Path

import httpx
from packaging.version import Version

from app.config.settings import ROOT, Settings
from app.domain.dependencies import Pin, ScanRequest, assess, load_pins
from app.domain.incidents import Alert, Blocked, Status, TransientFailure
from app.integrations.osv import AdvisorySource, FixtureSource, OSVClient
from app.persistence.contracts import ExecutionStore

FIXTURES = ROOT / "evals" / "datasets" / "osv"
MAX_CANDIDATES_PER_PIN = 8
MAX_CANDIDATE_LOOKUPS = 50


def findings(pin, advisories, source):
    result = []
    for advisory in advisories:
        state, fixes = assess(advisory, pin.package, pin.version)
        if state == "withdrawn":
            continue
        if state == "unaffected":
            state = "uncertain"
        reference = (f"evals/datasets/osv/advisories.json#{advisory.id}" if source == "fixtures"
                     else f"https://osv.dev/vulnerability/{advisory.id}")
        result.append({"id": advisory.id, "modified": advisory.modified, "status": state,
                       "fixed_versions": sorted(fixes), "reference": reference})
    return result


async def review(pins: list[Pin], client: AdvisorySource, source: str, emit):
    inventory = [(pin.package, pin.version) for pin in pins]
    reports = []
    matches = await client.lookup(inventory)
    emit("osv_inventory", count=len(pins), source=source)
    budget = MAX_CANDIDATE_LOOKUPS
    for pin in pins:
        entries = findings(pin, matches[(pin.package, pin.version)], source)
        if not entries:
            continue
        candidates = {version for entry in entries for version in entry["fixed_versions"]}
        examined: set[Version] = set()
        outcome = "manual_review"
        proposed = None
        checked = []
        reason = "No published fixed version could be verified in OSV."
        if any(entry["status"] == "uncertain" for entry in entries):
            reason = "An advisory range could not be reconciled with this exact lockfile version."
        else:
            while candidates and len(examined) < MAX_CANDIDATES_PER_PIN and budget:
                candidate = min(candidates)
                candidates.remove(candidate)
                if candidate in examined:
                    continue
                examined.add(candidate)
                budget -= 1
                query = (pin.package, candidate)
                current = findings(Pin(pin.package, candidate, pin.reference),
                                   (await client.lookup([query]))[query], source)
                checked.append({"version": str(candidate), "advisory_ids": [entry["id"] for entry in current]})
                if not current:
                    proposed = str(candidate)
                    outcome = "upgrade_suggested"
                    reason = "OSV returned no active advisory for this candidate in the configured source."
                    break
                if any(entry["status"] == "uncertain" for entry in current):
                    continue
                candidates.update(version for entry in current for version in entry["fixed_versions"]
                                  if version not in examined)
            if candidates and proposed is None and (not budget or len(examined) == MAX_CANDIDATES_PER_PIN):
                reason = "Candidate verification budget exhausted; manual review required."
        for entry in entries:
            entry["fixed_versions"] = [str(value) for value in entry["fixed_versions"]]
        reports.append({"package": pin.package, "locked_version": str(pin.version), "reference": pin.reference,
                        "proposed_version": proposed, "outcome": outcome, "reason": reason, "checks": checked,
                        "advisories": entries})
        emit("dependency_reviewed", package=pin.package, outcome=outcome,
             advisory_ids=[entry["id"] for entry in entries])
    return reports


def _source_path(config: Settings, request: ScanRequest):
    if request.target == "osv-demo" and config.osv_source == "fixtures":
        if request.lockfile != "requirements.lock":
            raise Blocked("The offline OSV fixture provides requirements.lock only.")
        path = FIXTURES / request.lockfile
    elif request.target == "on-call-agent" and config.osv_source == "live":
        path = ROOT / request.lockfile
    else:
        raise Blocked("Use the fixture inventory with fixture mode, or an authorized actual inventory with live OSV.")
    if path.is_symlink() or not path.is_file():
        raise Blocked("The selected, allowlisted lockfile is unavailable.")
    return path


def _write_report(directory: Path, report: dict):
    directory.mkdir(exist_ok=True, mode=0o700)
    lines = ["# Dependency update review", "", f"Target · {report['target']}",
             f"Advisory source · {report['advisory_source']}", f"Scanned pins · {report['pins_scanned']}", ""]
    if not report["findings"]:
        lines.append("No active matching advisory was reported by the configured source for these pins.")
    for entry in report["findings"]:
        package, version = entry["package"], entry["locked_version"]
        proposed = entry["proposed_version"] or "manual review"
        lines.extend([f"## {package} {version}", "", f"Lockfile · `{entry['reference']}`",
                      f"Proposed · {proposed}", entry["reason"]])
        lines.extend(f"- {item['id']} · {item['status']} · {item['reference']}"
                     for item in entry["advisories"])
        lines.append("")
    lines += ["## Human review", "", *report["limitations"]]
    for name, content in (("dependency-review.md", "\n".join(lines) + "\n"),
                          ("dependency-review.json", json.dumps(report, indent=2) + "\n")):
        temporary = directory / f".{name}.tmp"
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(directory / name)


async def execute_scan(store: ExecutionStore, settings: Settings, identifier: str, alert: Alert, request: ScanRequest):
    node = "scan_dependencies"

    def emit(event, **metadata):
        store.event(identifier, node, event, alert_id=alert.alert_id, **metadata)

    store.transition(identifier, Status.INVESTIGATING, node)
    emit("started", target=request.target, source=settings.osv_source)
    result = {"incident_id": identifier, "alert_id": alert.alert_id, "kind": "dependency",
              "target": request.target, "mode": settings.mode, "advisory_source": settings.osv_source}
    try:
        async with asyncio.timeout(settings.run_seconds):
            path = _source_path(settings, request)
            source = path.relative_to(ROOT).as_posix()
            pins = load_pins(path, source)
            if settings.osv_source == "fixtures":
                reports = await review(pins, FixtureSource(FIXTURES / "advisories.json"), "fixtures", emit)
            else:
                async with httpx.AsyncClient(base_url="https://api.osv.dev", timeout=8, trust_env=False) as client:
                    reports = await review(pins, OSVClient(client), "live", emit)
            result.update(
                status=Status.READY, lockfile=source, pins_scanned=len(pins), findings=reports,
                limitations=["The scan checks advisory data for exact PyPI pins.",
                             "Verify package availability and compatibility, regenerate the lockfile and run tests.",
                             "This workflow leaves dependency files unchanged and produces a local review."],
            )
            if settings.osv_source == "fixtures":
                result["limitations"].append("Advisories and packages in this offline dataset are fictional.")
            _write_report(store.directory / identifier, result)
            emit("review_prepared", findings=len(reports), package_changes_applied=0)
    except Blocked as exc:
        result.update(status=Status.BLOCKED, reason=str(exc))
    except TransientFailure as exc:
        result.update(status=Status.FAILED, reason=str(exc))
    except TimeoutError:
        result.update(status=Status.FAILED, reason="Dependency scan time budget exhausted.")
    except Exception as exc:
        result.update(status=Status.FAILED, reason=f"Dependency scan infrastructure error ({type(exc).__name__}).")
    store.transition(identifier, result["status"], "finalize", result)
    emit("finished", status=result["status"], reason=result.get("reason"))
