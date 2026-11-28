import asyncio
import logging
import tempfile
from collections import deque
from dataclasses import dataclass

import yt_dlp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import FSInputFile

from music_bot import storage
from music_bot.keyboards import audio_actions_keyboard
from music_bot.music import (
    AudioFileNotCreatedError,
    TrackNotFoundError,
    download_track,
    search_track,
)
from music_bot.settings import (
    DOWNLOAD_WORKERS,
    MAX_AUDIO_SIZE_BYTES,
    MAX_DURATION_SECONDS,
    MAX_PENDING_DOWNLOADS,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DownloadJob:
    chat_id: int
    user_id: int
    username: str | None
    query: str
    request_id: int
    status_message_id: int


class QueueFullError(Exception):
    pass


class QueueClosedError(Exception):
    pass


class DownloadQueue:
    def __init__(
        self,
        bot: Bot,
        worker_count: int = DOWNLOAD_WORKERS,
        max_pending: int = MAX_PENDING_DOWNLOADS,
        max_duration_seconds: int = MAX_DURATION_SECONDS,
        priority_user_ids: set[int] | None = None,
    ) -> None:
        if worker_count < 1:
            raise ValueError("worker_count must be at least one")
        if max_pending < 1:
            raise ValueError("max_pending must be at least one")

        self.bot = bot
        self.worker_count = worker_count
        self._max_pending = max_pending
        self._max_duration_seconds = max_duration_seconds
        self._priority_user_ids = set(priority_user_ids or ())
        self._priority_queue: deque[DownloadJob] = deque()
        self._normal_queue: deque[DownloadJob] = deque()
        self._active: dict[int, DownloadJob] = {}
        self._condition = asyncio.Condition()
        self._workers: list[asyncio.Task[None]] = []
        self._closing = False

    @property
    def priority_user_ids(self) -> frozenset[int]:
        return frozenset(self._priority_user_ids)

    def start(self) -> None:
        if self._workers:
            raise RuntimeError("Download queue has already been started.")
        self._workers = [
            asyncio.create_task(self._worker(), name=f"download-worker-{index}")
            for index in range(1, self.worker_count + 1)
        ]

    async def enqueue(self, job: DownloadJob) -> None:
        async with self._condition:
            if self._closing or not self._workers:
                raise QueueClosedError
            if len(self._priority_queue) + len(self._normal_queue) >= self._max_pending:
                raise QueueFullError
            target_queue = (
                self._priority_queue
                if job.user_id in self._priority_user_ids
                else self._normal_queue
            )
            target_queue.append(job)
            self._condition.notify()

    async def set_user_priority(self, user_id: int, enabled: bool) -> None:
        async with self._condition:
            if enabled:
                self._priority_user_ids.add(user_id)
            else:
                self._priority_user_ids.discard(user_id)

    async def set_limits(self, max_pending: int, max_duration_seconds: int) -> None:
        if max_pending < 1:
            raise ValueError("max_pending must be at least one")
        if max_duration_seconds < 60:
            raise ValueError("max_duration_seconds must be at least 60")
        async with self._condition:
            self._max_pending = max_pending
            self._max_duration_seconds = max_duration_seconds

    async def snapshot(self) -> tuple[list[DownloadJob], list[DownloadJob]]:
        async with self._condition:
            pending = list(self._priority_queue) + list(self._normal_queue)
            return list(self._active.values()), pending

    async def cancel_pending(self, request_id: int) -> bool:
        async with self._condition:
            for pending_queue in (self._priority_queue, self._normal_queue):
                for index, job in enumerate(pending_queue):
                    if job.request_id == request_id:
                        del pending_queue[index]
                        self._condition.notify_all()
                        break
                else:
                    continue
                break
            else:
                return False

        await storage.finish_request(request_id, "admin_cancelled")
        await self._set_status(job, "Администратор отменил запрос.")
        return True

    async def cancel_user_pending(self, user_id: int) -> int:
        cancelled: list[DownloadJob] = []
        async with self._condition:
            for pending_queue in (self._priority_queue, self._normal_queue):
                retained = deque()
                while pending_queue:
                    job = pending_queue.popleft()
                    if job.user_id == user_id:
                        cancelled.append(job)
                    else:
                        retained.append(job)
                pending_queue.extend(retained)
            if cancelled:
                self._condition.notify_all()

        for job in cancelled:
            await storage.finish_request(job.request_id, "admin_cancelled")
            await self._set_status(job, "Запрос отменён администратором.")
        return len(cancelled)

    async def stop(self) -> None:
        if not self._workers:
            return

        async with self._condition:
            self._closing = True
            self._condition.notify_all()
        await asyncio.gather(*self._workers)
        self._workers.clear()

    async def _worker(self) -> None:
        while True:
            async with self._condition:
                while (
                    not self._priority_queue
                    and not self._normal_queue
                    and not self._closing
                ):
                    await self._condition.wait()
                if self._closing and not self._priority_queue and not self._normal_queue:
                    return
                queue = self._priority_queue or self._normal_queue
                job = queue.popleft()
                self._active[job.request_id] = job

            try:
                await self._process(job)
            except Exception:
                logger.exception(
                    "Unexpected failure processing request %s",
                    job.request_id,
                )
                await self._fail(
                    job,
                    "worker_error",
                    "Не удалось обработать запрос. Попробуй ещё раз позже.",
                )
            finally:
                async with self._condition:
                    self._active.pop(job.request_id, None)
                    self._condition.notify_all()

    async def _process(self, job: DownloadJob) -> None:
        await self._set_status(job, "Ищу...")
        try:
            track = await asyncio.to_thread(search_track, job.query)
        except TrackNotFoundError:
            await self._fail(
                job,
                "not_found",
                "Не удалось найти трек. Попробуй уточнить запрос.",
            )
            return
        except yt_dlp.utils.DownloadError:
            logger.exception("Search failed for request %s", job.request_id)
            await self._fail(
                job,
                "search_error",
                "Ошибка поиска. Попробуй ещё раз позже.",
            )
            return

        await storage.set_request_source(job.request_id, track.source)
        if track.duration is None:
            await self._fail(
                job,
                "duration_unknown",
                "Не удалось определить длительность трека.",
            )
            return
        if track.duration > self._max_duration_seconds:
            await self._fail(
                job,
                "too_long",
                f"Трек длиннее {self._max_duration_seconds // 60} минут — "
                "скачивание отменено.",
            )
            return

        await self._set_status(job, "⬇️ Скачиваю аудио...")
        try:
            with tempfile.TemporaryDirectory(prefix="telegram_music_") as temp_dir:
                audio_path = await asyncio.to_thread(download_track, track, temp_dir)
                if audio_path.stat().st_size > MAX_AUDIO_SIZE_BYTES:
                    await self._fail(
                        job,
                        "too_large",
                        "Файл больше 49 МиБ — Telegram не сможет его принять.",
                    )
                    return

                await self._set_status(job, "📤 Отправляю аудио...")
                await self.bot.send_audio(
                    chat_id=job.chat_id,
                    audio=FSInputFile(audio_path),
                    title=track.title,
                    performer=track.artist,
                    caption=(
                        f"{track.title} — {track.artist}"
                        if track.artist
                        else track.title
                    ),
                    reply_markup=audio_actions_keyboard(track.url),
                )
        except AudioFileNotCreatedError:
            logger.exception("No audio file created for request %s", job.request_id)
            await self._fail(
                job,
                "audio_error",
                "Не удалось подготовить аудиофайл.",
            )
            return
        except yt_dlp.utils.DownloadError:
            logger.exception("Download failed for request %s", job.request_id)
            await self._fail(
                job,
                "download_error",
                "Ошибка скачивания или конвертации. Проверь FFmpeg и попробуй позже.",
            )
            return
        except OSError:
            logger.exception("Temporary audio file failed for request %s", job.request_id)
            await self._fail(
                job,
                "file_error",
                "Не удалось подготовить временный аудиофайл.",
            )
            return
        except TelegramAPIError:
            logger.exception("Telegram send failed for request %s", job.request_id)
            await self._fail(
                job,
                "telegram_error",
                "Не удалось отправить аудио. Возможно, Telegram временно недоступен.",
            )
            return

        await storage.finish_request(job.request_id, "success")
        await self._set_status(job, "✅ Готово!")

    async def _fail(self, job: DownloadJob, status: str, message: str) -> None:
        await storage.finish_request(job.request_id, status)
        await self._set_status(job, message)

    async def _set_status(self, job: DownloadJob, text: str) -> None:
        try:
            await self.bot.edit_message_text(
                chat_id=job.chat_id,
                message_id=job.status_message_id,
                text=text,
            )
        except TelegramAPIError:
            logger.warning(
                "Could not update status for request %s",
                job.request_id,
                exc_info=True,
            )
