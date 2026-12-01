"""Worker process: python -m presence_worker (needs a running Temporal service, see compose.yaml)."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from temporalio.client import Client
from temporalio.worker import Worker

from presence_worker.activities import apply_effect, prepare_draft
from presence_worker.client import TASK_QUEUE, connect
from presence_worker.workflows import ReferenceWorkflow

ACTIVITY_THREADS = 16


def build_worker(
    client: Client,
    task_queue: str,
    executor: ThreadPoolExecutor,
    activities: Sequence[Callable[..., Any]] = (prepare_draft, apply_effect),
    identity: str | None = None,
) -> Worker:
    """Sync activities run on `executor`, one thread per attempt, so each can hold a database transaction."""
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[ReferenceWorkflow],
        activities=list(activities),
        activity_executor=executor,
        max_concurrent_activities=ACTIVITY_THREADS,
        identity=identity,
    )


async def main() -> None:
    # shortcut: plain-text logs; R0-006 moves the worker to the shared JSON log format and OpenTelemetry metrics.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    client = await connect()
    with ThreadPoolExecutor(max_workers=ACTIVITY_THREADS) as executor:
        await build_worker(client, TASK_QUEUE, executor).run()


if __name__ == "__main__":
    asyncio.run(main())
