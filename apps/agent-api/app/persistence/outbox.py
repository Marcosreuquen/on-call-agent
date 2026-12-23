"""Durable completion notifications, independent of incident retries."""
from uuid import uuid4

from psycopg.types.json import Jsonb

MIGRATION = """
CREATE TABLE IF NOT EXISTS oncall_notifications (
    destination text NOT NULL,
    pr_url text NOT NULL,
    run_id text NOT NULL REFERENCES oncall_runs(id) ON DELETE CASCADE,
    payload jsonb NOT NULL,
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued','sending','sent','failed','unconfirmed')),
    attempts integer NOT NULL DEFAULT 0,
    available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_token text,
    lease_until timestamptz,
    PRIMARY KEY (destination, pr_url)
);
CREATE INDEX IF NOT EXISTS oncall_notifications_queued
    ON oncall_notifications(destination, available_at) WHERE state = 'queued';
CREATE INDEX IF NOT EXISTS oncall_notifications_sending
    ON oncall_notifications(destination, lease_until) WHERE state = 'sending';
"""


def _event(db, run_id, state, **data):
    db.execute("INSERT INTO oncall_events(run_id,node,type,data) VALUES(%s,'notification',%s,%s)",
               (run_id, state, Jsonb(data)))


def enqueue(db, destination, payload):
    row = db.execute("""
        INSERT INTO oncall_notifications(destination,pr_url,run_id,payload)
        VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING run_id
    """, (destination, payload["pr_url"], payload["incident_id"], Jsonb(payload))).fetchone()
    _event(db, payload["incident_id"], "queued" if row else "already_enqueued", pr_url=payload["pr_url"])


class Outbox:
    def __init__(self, pool, destination):
        self.pool, self.destination = pool, destination

    def claim(self):
        token = uuid4().hex
        with self.pool.connection() as db:
            expired = db.execute("""
                UPDATE oncall_notifications SET state='unconfirmed', lease_token=NULL, lease_until=NULL
                WHERE destination=%s AND state='sending' AND lease_until <= clock_timestamp()
                RETURNING run_id
            """, (self.destination,)).fetchall()
            for row in expired:
                _event(db, row["run_id"], "unconfirmed", reason="Worker stopped before confirming delivery.")
            return db.execute("""
                WITH next_message AS (
                    SELECT pr_url FROM oncall_notifications
                    WHERE destination=%s AND state='queued' AND available_at <= clock_timestamp()
                    ORDER BY available_at LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE oncall_notifications n SET state='sending', attempts=attempts+1,
                    lease_token=%s, lease_until=clock_timestamp() + interval '60 seconds'
                FROM next_message WHERE n.destination=%s AND n.pr_url=next_message.pr_url
                RETURNING n.run_id,n.pr_url,n.payload,n.attempts,n.lease_token
            """, (self.destination, token, self.destination)).fetchone()

    def finish(self, message, delivery):
        retrying = delivery.status == "retry" and message["attempts"] < 3
        state = "queued" if retrying else "failed" if delivery.status == "retry" else delivery.status
        delay = max(10 * 2 ** (message["attempts"] - 1), delivery.retry_after) if retrying else 0
        with self.pool.connection() as db:
            row = db.execute("""
                UPDATE oncall_notifications SET state=%s, lease_token=NULL, lease_until=NULL,
                    available_at=clock_timestamp() + %s * interval '1 second'
                WHERE destination=%s AND pr_url=%s AND state='sending'
                    AND lease_token=%s AND lease_until > clock_timestamp()
                RETURNING run_id
            """, (state, delay, self.destination, message["pr_url"], message["lease_token"])).fetchone()
            if row:
                _event(db, row["run_id"], "retry_scheduled" if retrying else state,
                       attempt=message["attempts"], reason=delivery.reason, http_status=delivery.http_status)
        return bool(row)
