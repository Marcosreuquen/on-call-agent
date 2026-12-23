from contextlib import contextmanager

from app.persistence.sqlite import Store


@contextmanager
def open_store(settings):
    if settings.store_backend == "postgres":
        from app.persistence.postgres import PostgresStore

        store = PostgresStore(settings)
        try:
            store.recover_interrupted()
            yield store
        finally:
            store.close()
        return

    import fcntl

    settings.data.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = settings.data / "server.lock"
    lock_path.touch(mode=0o600, exist_ok=True)
    with lock_path.open("r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another API process uses this ONCALL_DATA directory.") from None
        store = Store(settings.data, max_active=settings.max_active_runs)
        store.recover_interrupted()
        yield store
