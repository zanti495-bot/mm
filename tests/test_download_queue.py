import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram import Bot
from aiogram.enums import ParseMode

from music_bot.download_queue import (
    DownloadJob,
    DownloadQueue,
    QueueFullError,
)
from music_bot.music import Track, track_cache_key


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
    async def test_sends_audio_with_linked_caption_and_no_keyboard(self) -> None:
        bot = MagicMock(spec=Bot)
        bot.send_audio = AsyncMock()
        queue = DownloadQueue(bot=bot)
        track = Track(
            title="Song <title>",
            artist="Artist & Band",
            duration=180,
            url="https://example.com/song",
            source="Test",
        )

        def fake_to_thread(function, *args, **kwargs):
            if function.__name__ == "search_track":
                return track
            audio_path = Path(args[1]) / "song.mp3"
            audio_path.write_bytes(b"audio")
            return audio_path

        with (
            patch("music_bot.download_queue.INLINE_CACHE_CHANNEL_ID", None),
            patch(
                "music_bot.download_queue.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=fake_to_thread,
            ),
            patch(
                "music_bot.download_queue.storage.get_inline_audio_file_id",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "music_bot.download_queue.storage.set_request_source",
                new_callable=AsyncMock,
            ),
            patch(
                "music_bot.download_queue.storage.finish_request",
                new_callable=AsyncMock,
            ),
            patch.object(queue, "_set_status", new_callable=AsyncMock),
        ):
            await queue._process(job(1))

        kwargs = bot.send_audio.await_args.kwargs
        self.assertIn(
            "Song &lt;title&gt; — Artist &amp; Band\n\n"
            '<b><a href="https://t.me/musicat_bot">СКАЧАТЬ МУЗЫКУ</a></b>',
            kwargs["caption"],
        )
        self.assertEqual(kwargs["parse_mode"], ParseMode.HTML)
        self.assertNotIn("reply_markup", kwargs)

    async def test_caches_new_audio_in_channel_and_sends_its_file_id(self) -> None:
        bot = MagicMock(spec=Bot)
        bot.send_audio = AsyncMock(
            side_effect=[
                SimpleNamespace(audio=SimpleNamespace(file_id="cached-file-id")),
                SimpleNamespace(audio=SimpleNamespace(file_id="user-file-id")),
            ]
        )
        queue = DownloadQueue(bot=bot)
        track = Track(
            title="Song",
            artist="Artist",
            duration=180,
            url="https://example.com/song",
            source="Test",
        )

        def fake_to_thread(function, *args, **kwargs):
            if function.__name__ == "search_track":
                return track
            audio_path = Path(args[1]) / "song.mp3"
            audio_path.write_bytes(b"audio")
            return audio_path

        with (
            patch("music_bot.download_queue.INLINE_CACHE_CHANNEL_ID", -1001234567890),
            patch(
                "music_bot.download_queue.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=fake_to_thread,
            ),
            patch(
                "music_bot.download_queue.storage.get_inline_audio_file_id",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "music_bot.download_queue.storage.save_inline_audio_file_id",
                new_callable=AsyncMock,
            ) as save_file_id,
            patch(
                "music_bot.download_queue.storage.set_request_source",
                new_callable=AsyncMock,
            ),
            patch(
                "music_bot.download_queue.storage.finish_request",
                new_callable=AsyncMock,
            ),
            patch.object(queue, "_set_status", new_callable=AsyncMock),
        ):
            await queue._process(job(1))

        channel_send, user_send = (
            call.kwargs for call in bot.send_audio.await_args_list
        )
        self.assertEqual(channel_send["chat_id"], -1001234567890)
        self.assertEqual(user_send["audio"], "cached-file-id")
        save_file_id.assert_awaited_once_with(
            track_cache_key(track),
            "cached-file-id",
        )

    async def test_reuses_cached_audio_without_downloading(self) -> None:
        bot = MagicMock(spec=Bot)
        bot.send_audio = AsyncMock()
        queue = DownloadQueue(bot=bot)
        track = Track(
            title="Song",
            artist="Artist",
            duration=180,
            url="https://example.com/song",
            source="Test",
        )

        with (
            patch(
                "music_bot.download_queue.asyncio.to_thread",
                new_callable=AsyncMock,
                return_value=track,
            ) as to_thread,
            patch(
                "music_bot.download_queue.storage.get_inline_audio_file_id",
                new_callable=AsyncMock,
                return_value="cached-file-id",
            ) as get_file_id,
            patch(
                "music_bot.download_queue.storage.set_request_source",
                new_callable=AsyncMock,
            ),
            patch(
                "music_bot.download_queue.storage.finish_request",
                new_callable=AsyncMock,
            ),
            patch.object(queue, "_set_status", new_callable=AsyncMock),
        ):
            await queue._process(job(1))

        to_thread.assert_awaited_once()
        get_file_id.assert_awaited_once_with(track_cache_key(track))
        bot.send_audio.assert_awaited_once()
        self.assertEqual(bot.send_audio.await_args.kwargs["audio"], "cached-file-id")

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
