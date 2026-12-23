import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict, Field

from app.domain.incidents import Blocked


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Literal["osv-demo", "on-call-agent"]
    lockfile: Literal["requirements.lock", "requirements-embeddings.lock", "uv.lock"] = "requirements.lock"


class AffectedPackage(BaseModel):
    ecosystem: str
    name: str


class AffectedRange(BaseModel):
    type: str
    events: list[dict[str, str]] = Field(default_factory=list)


class Affected(BaseModel):
    package: AffectedPackage | None = None
    versions: list[str] = Field(default_factory=list)
    ranges: list[AffectedRange] = Field(default_factory=list)


class Advisory(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,149}$")
    modified: str
    withdrawn: str | None = None
    aliases: list[str] = Field(default_factory=list)
    affected: list[Affected] = Field(default_factory=list)


@dataclass(frozen=True)
class Pin:
    package: str
    version: Version
    reference: str


def _requirements(text: str, source: str):
    for line, raw in enumerate(text.splitlines(), 1):
        raw = raw.split(" #", 1)[0].strip()
        if not raw or raw.startswith("#"):
            continue
        if raw.endswith("\\") or raw.startswith("-"):
            raise Blocked(f"Unsupported requirement syntax in {source}#L{line}.")
        try:
            requirement = Requirement(raw)
            specs = list(requirement.specifier)
            if requirement.url or requirement.marker or len(specs) != 1 or specs[0].operator != "==":
                raise ValueError
            yield Pin(canonicalize_name(requirement.name), Version(specs[0].version), f"{source}#L{line}")
        except (ValueError, InvalidRequirement, InvalidVersion):
            raise Blocked(f"An exact, unconditional PyPI pin is required in {source}#L{line}.") from None


def _uv(text: str, source: str):
    try:
        entries = tomllib.loads(text)["package"]
        for index, entry in enumerate(entries):
            origin = entry["source"]
            if "virtual" in origin or "editable" in origin:
                continue
            if "registry" not in origin:
                raise ValueError
            registry = urlsplit(origin["registry"])
            if (registry.scheme != "https" or registry.netloc not in {"pypi.org", "www.pypi.org"}
                    or registry.path.rstrip("/") != "/simple" or registry.query or registry.fragment):
                raise ValueError
            yield Pin(canonicalize_name(entry["name"]), Version(entry["version"]), f"{source}#package[{index}]")
    except (KeyError, TypeError, ValueError):
        raise Blocked(f"{source} contains unsupported or non-PyPI sources.") from None


def load_pins(path: Path, source: str) -> list[Pin]:
    with path.open("rb") as file:
        data = file.read(256_001)
    if len(data) > 256_000:
        raise Blocked("Lockfile exceeds the scan size limit.")
    text = data.decode("utf-8")
    parsed = list(_uv(text, source) if path.name == "uv.lock" else _requirements(text, source))
    pins = {(pin.package, pin.version): pin for pin in reversed(parsed)}
    if not 0 < len(pins) <= 250:
        raise Blocked("The lockfile must contain between 1 and 250 distinct PyPI pins.")
    return sorted(pins.values(), key=lambda pin: (pin.package, pin.version))


def _versions(item: Affected):
    for value in item.versions:
        try:
            yield Version(value)
        except InvalidVersion:
            continue


def _ranges(affected_range: AffectedRange):
    if affected_range.type not in {"ECOSYSTEM", "SEMVER"}:
        return None
    intervals = []
    start = None
    active = False
    try:
        for event in affected_range.events:
            if len(event) != 1:
                return None
            event_type, raw = next(iter(event.items()))
            version = None if event_type == "introduced" and raw == "0" else Version(raw)
            if event_type == "introduced" and not active:
                if intervals and (version is None or version < intervals[-1][1]):
                    return None
                start, active = version, True
            elif event_type in {"fixed", "last_affected", "limit"} and active:
                if start is not None and version < start:
                    return None
                intervals.append((start, version, event_type))
                active = False
            else:
                return None
        if active:
            intervals.append((start, None, None))
        return intervals or None
    except InvalidVersion:
        return None


def assess(advisory: Advisory, package: str, version: Version) -> tuple[str, set[Version]]:
    """Check published version intervals. Only fixed events are upgrade candidates."""
    if advisory.withdrawn:
        return "withdrawn", set()
    records = [item for item in advisory.affected if item.package and item.package.ecosystem == "PyPI"
               and canonicalize_name(item.package.name) == package]
    if not records:
        return "uncertain", set()
    uncertain, affected, fixes = False, False, set()
    for item in records:
        published = set(_versions(item))
        affected |= version in published
        uncertain |= len(published) < len(set(item.versions)) or not (item.versions or item.ranges)
        for span in item.ranges:
            intervals = _ranges(span)
            if intervals is None:
                uncertain = True
                continue
            for start, end, ending in intervals:
                affected |= (start is None or start <= version) and (
                    end is None or version < end or ending == "last_affected" and version == end
                )
                if ending == "fixed" and end > version and not end.is_prerelease:
                    fixes.add(end)
    return ("affected" if affected else "uncertain" if uncertain else "unaffected"), fixes
