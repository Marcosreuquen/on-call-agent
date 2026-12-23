import json
import logging
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from app.domain.incidents import Alert, Status, TERMINAL

logger = logging.getLogger("uvicorn.error")


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


class Store:
    def __init__(self, directory: Path, max_active: int = 4):
        self.max_active = max_active
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "runs.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, mode TEXT, alert TEXT, status TEXT,
                    node TEXT, created_at TEXT, updated_at TEXT, result TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY, run_id TEXT, at TEXT, node TEXT, type TEXT, data TEXT
                );
                CREATE INDEX IF NOT EXISTS events_run ON events(run_id, seq);
            """)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(runs)")}
            if "dedupe_key" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN dedupe_key TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS runs_dedupe ON runs(dedupe_key)")
            db.execute("""CREATE INDEX IF NOT EXISTS runs_source
                          ON runs(json_extract(alert, '$.source'), created_at DESC, id DESC)""")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def create(self, alert: Alert, mode: str) -> str | None:
        return self.reserve(alert, mode)[0]

    def reserve(self, alert: Alert, mode: str, dedupe_key: str | None = None) -> tuple[str | None, bool]:
        identifier, at = uuid4().hex, timestamp()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if dedupe_key:
                existing = db.execute("SELECT id FROM runs WHERE dedupe_key=?", (dedupe_key,)).fetchone()
                if existing:
                    return existing["id"], False
            slots = db.execute(
                "SELECT count(*) FROM runs WHERE status NOT IN (?, ?, ?)", TERMINAL
            ).fetchone()[0]
            if slots >= self.max_active:
                return None, False
            db.execute("""INSERT INTO runs(id,mode,alert,status,created_at,updated_at,dedupe_key)
                          VALUES (?, ?, ?, ?, ?, ?, ?)""",
                       (identifier, mode, alert.model_dump_json(), Status.RECEIVED, at, at, dedupe_key))
        return identifier, True

    def publication_checkpoint(self, identifier, proposal):
        # The inline workflow writes checkpoints directly to the local artifact.
        return None

    def transition(self, identifier, status, node, result=None):
        with self.db() as db:
            db.execute("UPDATE runs SET status=?, node=?, updated_at=?, result=? WHERE id=?",
                       (status, node, timestamp(), json.dumps(result) if result is not None else None, identifier))

    def event(self, identifier, node, event_type, **data):
        at = timestamp()
        with self.db() as db:
            db.execute("INSERT INTO events(run_id,at,node,type,data) VALUES (?,?,?,?,?)",
                       (identifier, at, node, event_type, json.dumps(data)))
        logger.info(json.dumps({"execution_id": identifier, "node": node, "type": event_type, "at": at, **data}))

    def recent(self, source, limit):
        with self.db() as db:
            rows = db.execute(
                """SELECT id, status, created_at, json_extract(alert, '$.alert_id') AS alert_id,
                          json_extract(alert, '$.service') AS service FROM runs
                   WHERE json_extract(alert, '$.source') = ? ORDER BY created_at DESC, id DESC LIMIT ?""",
                (source, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get(self, identifier):
        with self.db() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (identifier,)).fetchone()
        if row is None:
            return None
        run = dict(row)
        run.pop("dedupe_key", None)
        run["result"] = json.loads(run["result"]) if run["result"] else None
        run["alert"] = json.loads(run["alert"])
        return run

    def events(self, identifier, after, limit, alert_id):
        with self.db() as db:
            rows = db.execute(
                "SELECT seq, at, node, type, data FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
                (identifier, after, limit),
            ).fetchall()
        return [{**dict(row), "data": json.loads(row["data"]), "execution_id": identifier,
                 "alert_id": alert_id} for row in rows]

    def recover_interrupted(self):
        with self.db() as db:
            rows = db.execute("SELECT id, mode FROM runs WHERE status NOT IN (?, ?, ?)", TERMINAL).fetchall()
            for row in rows:
                db.execute("UPDATE runs SET status=?, updated_at=?, result=? WHERE id=?",
                           (Status.FAILED, timestamp(), json.dumps({
                               "status": Status.FAILED, "mode": row["mode"],
                               "reason": "Server stopped before completion; run again to retry.",
                           }), row["id"]))
                db.execute("INSERT INTO events(run_id,at,node,type,data) VALUES (?,?,?,?,?)",
                           (row["id"], timestamp(), "finalize", "interrupted", "{}"))
