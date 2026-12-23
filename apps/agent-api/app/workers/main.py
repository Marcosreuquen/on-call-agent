"""Durable PostgreSQL worker. Run with python -m app.workers.main."""
import argparse
import asyncio
import logging
import signal

from psycopg import Error
from psycopg_pool import PoolTimeout

from app.config.settings import settings_from_env
from app.domain.dependencies import ScanRequest
from app.domain.incidents import Status, TERMINAL
from app.integrations.monitoring import configured_monitors
from app.integrations.notification_adapters import configured_notifier
from app.integrations.notifications import completion_message
from app.persistence.factory import open_store
from app.persistence.outbox import Outbox
from app.persistence.queue import AttemptStore, LeaseLost, PostgresQueue

LOGGER = logging.getLogger("oncall.worker")


async def dispatch(attempt, job, settings, monitors):
    payload = job.payload
    policy = payload.get("publication")
    allowed_publication = (
        bool(policy) and settings.publish
        and policy == {"repo": settings.github_repo, "base": settings.github_base}
    )
    if policy and not allowed_publication:
        attempt.event(job.identifier, "queue", "publication_disabled_by_worker_policy", alert_id=job.alert.alert_id)
    selected = settings.model_copy(update={"mode": job.mode, "publish": allowed_publication, "rag": payload["rag"]})
    if payload["kind"] == "dependency":
        from app.agent.dependencies import execute_scan

        source = payload["osv_source"]
        if source == "live" and settings.osv_source != "live":
            result = {"status": Status.BLOCKED, "mode": job.mode, "kind": "dependency",
                      "incident_id": job.identifier, "alert_id": job.alert.alert_id,
                      "reason": "Worker policy has disabled live OSV requests."}
            attempt.transition(job.identifier, Status.BLOCKED, "finalize", result)
            return
        selected = selected.model_copy(update={"osv_source": source})
        await execute_scan(attempt, selected, job.identifier, job.alert, ScanRequest.model_validate(payload["scan"]))
    else:
        from app.agent.booking import execute

        monitor = monitors.get(job.alert.source)
        if job.alert.source != "api" and monitor is None:
            attempt.transition(job.identifier, Status.BLOCKED, "finalize", {
                "status": Status.BLOCKED, "mode": job.mode, "incident_id": job.identifier,
                "alert_id": job.alert.alert_id, "reason": "The worker does not register this monitoring adapter.",
            })
            return
        await execute(attempt, selected, job.identifier, job.alert, monitor=monitor)


class Worker:
    def __init__(self, store, settings, *, handler=dispatch, monitors=None):
        self.store = store
        self.settings = settings
        self.queue = PostgresQueue(store, settings.queue_lease_seconds)
        self.handler = handler
        self.monitors = configured_monitors(settings) if monitors is None else monitors
        self.notifier = configured_notifier(settings)
        self.outbox = Outbox(store.pool, self.notifier.destination) if self.notifier else None

    async def _heartbeat(self, job):
        while True:
            await asyncio.sleep(self.settings.queue_lease_seconds / 3)
            await asyncio.to_thread(self.queue.heartbeat, job)

    async def _run(self, job, attempt):
        async with asyncio.timeout(self.settings.run_seconds + 10):
            await self.handler(attempt, job, self.settings, self.monitors)
        if not attempt.result or attempt.result.get("status") not in TERMINAL:
            raise RuntimeError("Execution did not produce a terminal result.")
        return attempt.result

    async def deliver_notification(self):
        if self.outbox is None:
            return False
        message = await asyncio.to_thread(self.outbox.claim)
        if not message:
            return False
        delivery = await self.notifier.send(message["payload"])
        confirmed = await asyncio.to_thread(self.outbox.finish, message, delivery)
        LOGGER.info("Completion notification %s · run %s · %s",
                    self.notifier.channel, message["run_id"], delivery.status if confirmed else "lease_lost")
        return True

    async def process_one(self):
        await asyncio.to_thread(self.queue.recover)
        job = await asyncio.to_thread(self.queue.claim)
        if job is None:
            return await self.deliver_notification()
        tasks = []
        try:
            attempt = AttemptStore(self.queue, job, self.store.directory)
            work = asyncio.create_task(self._run(job, attempt))
            heartbeat = asyncio.create_task(self._heartbeat(job))
            tasks = [work, heartbeat]
            completed, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if heartbeat in completed:
                await heartbeat
            result = await work
        except (LeaseLost, Error, PoolTimeout) as exc:
            LOGGER.warning("Attempt %s lost its database lease (%s)", job.identifier, type(exc).__name__)
            return True
        except Exception as exc:
            result = {"status": Status.FAILED, "mode": job.mode, "incident_id": job.identifier,
                      "alert_id": job.alert.alert_id, "reason": f"Worker execution failed ({type(exc).__name__})."}
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        result = {**result, "queue_attempt": job.attempt}
        message = completion_message(job, result, self.settings.github_repo) if self.notifier else None
        notification = (self.notifier.destination, message) if message else None
        try:
            await asyncio.to_thread(self.queue.finish, job, result, notification)
        except LeaseLost:
            LOGGER.warning("Attempt %s expired before acknowledgement", job.identifier)
            return True
        await self.deliver_notification()
        return True

    async def serve(self, stop):
        while not stop.is_set():
            try:
                if await self.process_one():
                    continue
            except (Error, PoolTimeout) as exc:
                LOGGER.warning("Queue polling interrupted (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.settings.queue_poll_seconds)
            except TimeoutError:
                continue


async def serve(settings, once):
    if settings.store_backend != "postgres":
        raise RuntimeError("Durable workers require PostgreSQL state and ONCALL_DSN.")
    with open_store(settings) as store:
        worker = Worker(store, settings)
        if once:
            await worker.process_one()
            return
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await worker.serve(stop)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Claim and process at most one available job.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(serve(settings_from_env(), args.once))


if __name__ == "__main__":
    main()
