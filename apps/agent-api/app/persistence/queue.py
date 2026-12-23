import json
import logging
from dataclasses import dataclass
from uuid import uuid4

from psycopg.types.json import Jsonb

from app.domain.incidents import Alert, Status, TERMINAL
from app.persistence.outbox import enqueue

LOGGER = logging.getLogger("uvicorn.error")


class LeaseLost(RuntimeError):
    """The attempt no longer owns the job."""


@dataclass(frozen=True)
class Job:
    identifier: str
    token: str
    attempt: int
    mode: str
    alert: Alert
    payload: dict


def _event(db, identifier, node, kind, data):
    db.execute("INSERT INTO oncall_events(run_id,node,type,data) VALUES(%s,%s,%s,%s)",
               (identifier, node, kind, Jsonb(data)))


class PostgresQueue:
    def __init__(self, store, lease_seconds):
        self.pool = store.pool
        self.lease_seconds = lease_seconds

    def _owned(self, db, job):
        row = db.execute("""SELECT * FROM oncall_jobs WHERE run_id=%s AND state='running'
                            AND lease_token=%s AND lease_until > clock_timestamp() FOR UPDATE""",
                         (job.identifier, job.token)).fetchone()
        if row is None:
            raise LeaseLost("Execution lease lost.")
        return row

    def heartbeat(self, job):
        with self.pool.connection() as db:
            self._owned(db, job)
            db.execute("""UPDATE oncall_jobs SET lease_until=clock_timestamp() + %s * interval '1 second'
                          WHERE run_id=%s""", (self.lease_seconds, job.identifier))

    def claim(self):
        token = uuid4().hex
        with self.pool.connection() as db:
            row = db.execute("""
                WITH next_job AS (
                  SELECT run_id FROM oncall_jobs WHERE state='queued' AND attempts < max_attempts AND available_at <= clock_timestamp()
                  ORDER BY available_at, run_id LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE oncall_jobs j SET state='running', attempts=j.attempts+1, lease_token=%s,
                    lease_until=clock_timestamp() + %s * interval '1 second'
                FROM next_job, oncall_runs r
                WHERE j.run_id=next_job.run_id AND r.id=j.run_id
                RETURNING j.run_id,j.payload,j.attempts,r.mode,r.alert
            """, (token, self.lease_seconds)).fetchone()
            if not row:
                return None
            job = Job(row["run_id"], token, row["attempts"], row["mode"], Alert.model_validate(row["alert"]),
                      row["payload"])
            _event(db, job.identifier, "queue", "claimed",
                   {"alert_id": job.alert.alert_id, "queue_attempt": job.attempt})
        return job

    def recover(self):
        with self.pool.connection() as db:
            jobs = db.execute("""SELECT j.*,r.alert,r.mode FROM oncall_jobs j
                                 JOIN oncall_runs r ON r.id=j.run_id
                                 WHERE j.state='running' AND j.lease_until <= clock_timestamp()
                                 ORDER BY j.lease_until LIMIT 32 FOR UPDATE OF j SKIP LOCKED""").fetchall()
            for row in jobs:
                _event(db, row["run_id"], "queue", "lease_expired",
                       {"alert_id": row["alert"]["alert_id"], "queue_attempt": row["attempts"]})
                self._failure(db, row, {"status": Status.FAILED, "mode": row["mode"],
                                       "incident_id": row["run_id"], "alert_id": row["alert"]["alert_id"],
                                       "reason": "Worker lease expired before completion."})

    def _failure(self, db, row, result):
        identifier = row["run_id"]
        data = {"alert_id": result.get("alert_id"), "queue_attempt": row["attempts"], "reason": result.get("reason")}
        if row["publication"] is None and row["attempts"] < row["max_attempts"]:
            delay = min(300, row["retry_seconds"] * 2 ** (row["attempts"] - 1))
            db.execute("""UPDATE oncall_jobs SET state='queued',lease_token=NULL,lease_until=NULL,
                          available_at=clock_timestamp() + %s * interval '1 second' WHERE run_id=%s""",
                       (delay, identifier))
            db.execute("""UPDATE oncall_runs SET status='received',node='queue',result=NULL,
                          updated_at=clock_timestamp() WHERE id=%s""", (identifier,))
            _event(db, identifier, "queue", "retry_scheduled", {**data, "delay_seconds": delay})
            return
        if row["publication"] is not None:
            result = {**result, "proposal": row["publication"],
                      "reason": "Publication may have started. Reconcile the recorded GitHub operations before retrying."}
        self._complete(db, row, result, "dead")
        _event(db, identifier, "queue", "exhausted" if row["publication"] is None else "publication_review_required",
               {**data, "reason": result.get("reason")})

    def _complete(self, db, row, result, state):
        identifier = row["run_id"]
        db.execute("UPDATE oncall_jobs SET state=%s,lease_token=NULL,lease_until=NULL WHERE run_id=%s",
                   (state, identifier))
        db.execute("""UPDATE oncall_runs SET status=%s,node='finalize',result=%s,
                      updated_at=clock_timestamp() WHERE id=%s""", (result["status"], Jsonb(result), identifier))

    def finish(self, job, result, notification=None):
        with self.pool.connection() as db:
            row = self._owned(db, job)
            if result["status"] == Status.FAILED:
                self._failure(db, row, result)
            else:
                self._complete(db, row, result, "done")
                if notification is not None:
                    enqueue(db, *notification)
                _event(db, job.identifier, "queue", "acknowledged",
                       {"alert_id": job.alert.alert_id, "queue_attempt": job.attempt, "status": result["status"]})

    def transition(self, job, status, node):
        with self.pool.connection() as db:
            self._owned(db, job)
            db.execute("""UPDATE oncall_runs SET status=%s,node=%s,updated_at=clock_timestamp()
                          WHERE id=%s""", (status, node, job.identifier))

    def event(self, job, node, kind, data):
        details = {**data, "queue_attempt": job.attempt}
        with self.pool.connection() as db:
            self._owned(db, job)
            _event(db, job.identifier, node, kind, details)
        LOGGER.info(json.dumps({"execution_id": job.identifier, "node": node, "type": kind, **details}))

    def publication_checkpoint(self, job, proposal):
        with self.pool.connection() as db:
            self._owned(db, job)
            db.execute("UPDATE oncall_jobs SET publication=%s WHERE run_id=%s",
                       (Jsonb(proposal), job.identifier))


class AttemptStore:
    """Scopes writes to one lease, and holds the result until the queue acknowledges it."""

    def __init__(self, queue, job, directory):
        self.queue = queue
        self.job = job
        self.directory = directory / "queue-attempts" / job.identifier / str(job.attempt)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.result = None

    def transition(self, identifier, status, node, result=None):
        if status in TERMINAL:
            self.result = result
        else:
            self.queue.transition(self.job, status, node)

    def event(self, identifier, node, event_type, **data):
        self.queue.event(self.job, node, event_type, data)

    def publication_checkpoint(self, identifier, proposal):
        self.queue.publication_checkpoint(self.job, proposal)
