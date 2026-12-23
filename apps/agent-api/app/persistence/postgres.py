import json
import logging
from datetime import UTC, datetime
from uuid import uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.domain.incidents import Status, TERMINAL
from app.persistence.outbox import MIGRATION as NOTIFICATION_MIGRATION

LOGGER = logging.getLogger("uvicorn.error")

MIGRATION = """
CREATE TABLE IF NOT EXISTS oncall_runs (
    id text PRIMARY KEY, mode text NOT NULL, alert jsonb NOT NULL, status text NOT NULL,
    node text, created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL, result jsonb
);
ALTER TABLE oncall_runs ADD COLUMN IF NOT EXISTS dedupe_key text;
CREATE UNIQUE INDEX IF NOT EXISTS oncall_runs_dedupe ON oncall_runs(dedupe_key);
CREATE INDEX IF NOT EXISTS oncall_runs_source ON oncall_runs((alert->>'source'), created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS oncall_runs_active ON oncall_runs(expires_at)
    WHERE status IN ('received','investigating','reproducing','fixing','validating');
CREATE TABLE IF NOT EXISTS oncall_events (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL REFERENCES oncall_runs(id) ON DELETE CASCADE,
    at timestamptz NOT NULL DEFAULT now(), node text NOT NULL, type text NOT NULL, data jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS oncall_events_run ON oncall_events(run_id, seq);
CREATE TABLE IF NOT EXISTS oncall_jobs (
    run_id text PRIMARY KEY REFERENCES oncall_runs(id) ON DELETE CASCADE,
    payload jsonb NOT NULL,
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','running','done','dead')),
    attempts integer NOT NULL DEFAULT 0,
    max_attempts integer NOT NULL CHECK (max_attempts >= 1),
    retry_seconds integer NOT NULL CHECK (retry_seconds >= 1),
    available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_token text, lease_until timestamptz,
    publication jsonb,
    CHECK ((lease_token IS NOT NULL AND lease_until IS NOT NULL) = (state = 'running'))
);
CREATE INDEX IF NOT EXISTS oncall_jobs_pending ON oncall_jobs(available_at, run_id)
    WHERE state = 'queued';
CREATE INDEX IF NOT EXISTS oncall_jobs_running ON oncall_jobs(lease_until, run_id)
    WHERE state = 'running';
"""

EXPIRED = """
WITH interrupted AS (
    UPDATE oncall_runs SET status = 'failed', node = 'finalize', updated_at = now(),
        result = jsonb_build_object('status','failed','mode',mode,
            'reason','Execution lease expired; submit the alert again to retry.')
    WHERE status <> ALL(%s) AND expires_at <= now()
      AND NOT EXISTS (SELECT 1 FROM oncall_jobs WHERE run_id = oncall_runs.id)
    RETURNING id, alert
)
INSERT INTO oncall_events(run_id,node,type,data)
SELECT id,'finalize','interrupted',jsonb_build_object('alert_id',alert->>'alert_id') FROM interrupted
"""


def _configure_connection(connection):
    connection.execute("SET statement_timeout = '5s'")
    connection.commit()


class PostgresStore:
    def __init__(self, settings):
        if not settings.dsn:
            raise RuntimeError("PostgreSQL state requires ONCALL_DSN.")
        self.directory = settings.data
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.max_active = settings.max_active_runs
        self.lease_seconds = settings.run_seconds + 30
        self.queue_max_attempts = settings.queue_max_attempts
        self.queue_retry_seconds = settings.queue_retry_seconds
        self.pool = ConnectionPool(
            settings.dsn.get_secret_value(), min_size=1, max_size=5, timeout=5,
            kwargs={"row_factory": dict_row, "connect_timeout": 4},
            configure=_configure_connection, open=False,
        )
        try:
            self.pool.open(wait=True, timeout=6)
            with self.pool.connection() as db:
                db.execute("SELECT pg_advisory_xact_lock(523269399, 1)")
                db.execute(MIGRATION)
                db.execute(NOTIFICATION_MIGRATION)
        except Exception:
            self.pool.close()
            raise

    def close(self):
        self.pool.close()

    def recover_interrupted(self):
        with self.pool.connection() as db:
            db.execute(EXPIRED, (list(TERMINAL),))

    def create(self, alert, mode):
        return self.reserve(alert, mode)[0]

    def reserve(self, alert, mode, dedupe_key=None, *, job=None):
        identifier = uuid4().hex
        with self.pool.connection() as db:
            db.execute("SELECT pg_advisory_xact_lock(523269399, 2)")
            db.execute(EXPIRED, (list(TERMINAL),))
            if dedupe_key:
                existing = db.execute("SELECT id FROM oncall_runs WHERE dedupe_key=%s", (dedupe_key,)).fetchone()
                if existing:
                    return existing["id"], False
            active = db.execute("SELECT count(*) AS total FROM oncall_runs WHERE status <> ALL(%s)",
                                (list(TERMINAL),)).fetchone()["total"]
            if active >= self.max_active:
                return None, False
            db.execute("""INSERT INTO oncall_runs(id,mode,alert,status,expires_at,dedupe_key)
                          VALUES(%s,%s,%s,%s,now() + %s * interval '1 second',%s)""",
                       (identifier, mode, Jsonb(alert.model_dump()), Status.RECEIVED, self.lease_seconds, dedupe_key))
            if job is not None:
                db.execute("""INSERT INTO oncall_jobs(run_id,payload,max_attempts,retry_seconds)
                              VALUES(%s,%s,%s,%s)""",
                           (identifier, Jsonb(job), self.queue_max_attempts, self.queue_retry_seconds))
                db.execute("""INSERT INTO oncall_events(run_id,node,type,data)
                              VALUES(%s,'api','received',%s)""",
                           (identifier, Jsonb({"alert_id": alert.alert_id, "mode": mode,
                                              "source": alert.source, "durable": True})))
        return identifier, True

    def publication_checkpoint(self, identifier, proposal):
        # Inline callers persist the publication checkpoint with their local artifacts.
        return None

    def transition(self, identifier, status, node, result=None):
        with self.pool.connection() as db:
            db.execute("""UPDATE oncall_runs SET status=%s,node=%s,updated_at=now(),result=%s
                          WHERE id=%s AND status <> ALL(%s)""",
                       (status, node, Jsonb(result) if result is not None else None, identifier, list(TERMINAL)))

    def event(self, identifier, node, event_type, **data):
        with self.pool.connection() as db:
            db.execute("INSERT INTO oncall_events(run_id,node,type,data) VALUES(%s,%s,%s,%s)",
                       (identifier, node, event_type, Jsonb(data)))
        LOGGER.info(json.dumps({"execution_id": identifier, "node": node, "type": event_type,
                                "at": datetime.now(UTC).isoformat(), **data}))

    def recent(self, source, limit):
        with self.pool.connection() as db:
            return db.execute(
                """SELECT id, status, created_at, alert->>'alert_id' AS alert_id, alert->>'service' AS service
                   FROM oncall_runs WHERE alert->>'source' = %s
                   ORDER BY created_at DESC, id DESC LIMIT %s""", (source, limit),
            ).fetchall()

    def get(self, identifier):
        with self.pool.connection() as db:
            run = db.execute("""SELECT r.id,r.mode,r.alert,r.status,r.node,r.created_at,r.updated_at,r.result,
                                        j.state,j.attempts,j.max_attempts,j.available_at
                                 FROM oncall_runs r LEFT JOIN oncall_jobs j ON j.run_id=r.id WHERE r.id=%s""",
                             (identifier,)).fetchone()
            if not run:
                return None
            state = run.pop("state")
            queue = {key: run.pop(key) for key in ("attempts", "max_attempts", "available_at")}
            if state is not None:
                run["queue"] = {"state": state, **queue}
            return run

    def events(self, identifier, after, limit, alert_id):
        with self.pool.connection() as db:
            rows = db.execute("""SELECT seq,at,node,type,data FROM oncall_events
                                 WHERE run_id=%s AND seq>%s ORDER BY seq LIMIT %s""",
                              (identifier, after, limit)).fetchall()
        return [{**row, "execution_id": identifier, "alert_id": alert_id} for row in rows]
