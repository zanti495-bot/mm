import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram import Bot

from music_bot.download_queue import (
    DownloadJob,
    DownloadQueue,
    QueueFullError,
)


class ControlledQueue(DownloadQueue):
    def __init__(self, worker_count: int, max_pending: int) -> None:
        super().__init__(
            bot=MagicMock(spec=Bot),
            worker_count=worker_count,
            max_pending=max_pending,
        )
        self.started: list[int] = []
        self.active = 0
        self.max_active = 0
        self.release = asyncio.Event()
        self.expected_started = asyncio.Event()
        self.second_started = asyncio.Event()

    async def _process(self, job: DownloadJob) -> None:
        self.started.append(job.request_id)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        if len(self.started) >= self.worker_count:
            self.expected_started.set()
        if len(self.started) >= 2:
            self.second_started.set()
        await self.release.wait()
        self.active -= 1


def job(request_id: int, user_id: int | None = None) -> DownloadJob:
    job_user_id = request_id if user_id is None else user_id
    return DownloadJob(
        chat_id=1,
        user_id=job_user_id,
        username=f"user{job_user_id}",
        query=f"track {request_id}",
        request_id=request_id,
        status_message_id=request_id,
    )


class DownloadQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_processes_jobs_concurrently_in_fifo_start_order(self) -> None:
        queue = ControlledQueue(worker_count=2, max_pending=2)
        queue.start()
        try:
            await queue.enqueue(job(1))
            await queue.enqueue(job(2))
            await asyncio.wait_for(queue.expected_started.wait(), timeout=1)

            await queue.enqueue(job(3))
            self.assertEqual(queue.started, [1, 2])
            self.assertEqual(queue.max_active, 2)
        finally:
            queue.release.set()
            await queue.stop()

        self.assertEqual(queue.started, [1, 2, 3])

    async def test_rejects_jobs_after_pending_capacity_is_reached(self) -> None:
        queue = ControlledQueue(worker_count=1, max_pending=1)
        queue.start()
        try:
            await queue.enqueue(job(1))
            await asyncio.wait_for(queue.expected_started.wait(), timeout=1)

            await queue.enqueue(job(2))
            with self.assertRaises(QueueFullError):
                await queue.enqueue(job(3))
        finally:
            queue.release.set()
            await queue.stop()

        self.assertEqual(queue.started, [1, 2])

    async def test_persistent_priority_jobs_are_taken_before_normal_jobs(self) -> None:
        queue = ControlledQueue(worker_count=1, max_pending=4)
        await queue.set_user_priority(2, True)
        queue.start()
        try:
            await queue.enqueue(job(1))
            await asyncio.wait_for(queue.expected_started.wait(), timeout=1)
            await queue.enqueue(job(3))
            await queue.enqueue(job(2))
            queue.release.set()
            await asyncio.wait_for(queue.second_started.wait(), timeout=1)
            self.assertEqual(queue.started[:2], [1, 2])
            await queue.stop()
        finally:
            queue.release.set()

        self.assertEqual(queue.started, [1, 2, 3])

    async def test_admin_can_cancel_a_pending_request(self) -> None:
        queue = ControlledQueue(worker_count=1, max_pending=3)
        queue.start()
        try:
            await queue.enqueue(job(1))
            await asyncio.wait_for(queue.expected_started.wait(), timeout=1)
            await queue.enqueue(job(2))

            with (
                patch(
                    "music_bot.download_queue.storage.finish_request",
                    new_callable=AsyncMock,
                ) as finish_request,
                patch.object(queue, "_set_status", new_callable=AsyncMock),
            ):
                self.assertTrue(await queue.cancel_pending(2))
                finish_request.assert_awaited_once_with(2, "admin_cancelled")
                self.assertFalse(await queue.cancel_pending(2))

            queue.release.set()
            await queue.stop()
        finally:
            queue.release.set()

        self.assertEqual(queue.started, [1])

    async def test_banning_user_can_cancel_only_their_pending_jobs(self) -> None:
        queue = ControlledQueue(worker_count=1, max_pending=4)
        queue.start()
        try:
            await queue.enqueue(job(1))
            await asyncio.wait_for(queue.expected_started.wait(), timeout=1)
            await queue.enqueue(job(2))
            await queue.enqueue(job(3))
            await queue.enqueue(job(4, user_id=2))

            with (
                patch(
                    "music_bot.download_queue.storage.finish_request",
                    new_callable=AsyncMock,
                ) as finish_request,
                patch.object(queue, "_set_status", new_callable=AsyncMock),
            ):
                cancelled = await queue.cancel_user_pending(2)
                self.assertEqual(cancelled, 2)
                self.assertEqual(finish_request.await_count, 2)
                _, pending = await queue.snapshot()
                self.assertEqual([item.request_id for item in pending], [3])

            queue.release.set()
            await queue.stop()
        finally:
            queue.release.set()

        self.assertEqual(queue.started, [1, 3])


if __name__ == "__main__":
    unittest.main()
