from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Status(StrEnum):
    RECEIVED = "received"
    INVESTIGATING = "investigating"
    REPRODUCING = "reproducing"
    FIXING = "fixing"
    VALIDATING = "validating"
    READY = "ready_for_review"
    BLOCKED = "blocked"
    FAILED = "failed"


TERMINAL = (Status.READY, Status.BLOCKED, Status.FAILED)


class Alert(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    alert_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$")
    service: str = Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")
    severity: Literal["low", "medium", "high", "critical", "unknown"]
    summary: str = Field(min_length=1, max_length=300)
    kind: Literal["operational", "dependency"] = "operational"
    source: str = Field("api", pattern=r"^[a-z][a-z0-9-]{0,31}$")
    observed_at: str | None = Field(default=None, max_length=64)


class Evidence(BaseModel):
    ref: str
    text: str
    source: str


class Structured(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Hypothesis(Structured):
    statement: str = Field(min_length=1, max_length=450)
    uncertainty: str = Field(min_length=1, max_length=300)
    refs: list[str] = Field(min_length=1, max_length=10)


class Reproduction(Structured):
    reference: Literal["fixture-timeout"]
    expected_status: Literal[504]
    baseline_status: Literal[500]


class FileChange(Structured):
    path: str = Field(max_length=140)
    content: str = Field(min_length=1, max_length=10000)


class Fix(Structured):
    summary: str = Field(max_length=300)
    files: list[FileChange] = Field(min_length=1, max_length=2)


class PullRequestSummary(Structured):
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=400)


class Blocked(Exception):
    """An execution cannot safely progress to validation or review."""


class TransientFailure(Exception):
    """Infrastructure failure that can be retried before an external mutation."""
