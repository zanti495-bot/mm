import asyncio
import csv
import hashlib
import io
import logging
import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from importlib.metadata import PackageNotFoundError, version

import aiosqlite
import yt_dlp
from aiogram import Bot, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InputTextMessageContent,
    Message,
    User,
)

from music_bot import storage
from music_bot.download_queue import (
    DownloadJob,
    DownloadQueue,
    QueueClosedError,
    QueueFullError,
)
from music_bot.flyer import (
    FlyerAPIError,
    flyer_client,
    flyer_gate_middleware,
)
from music_bot.music import (
    AudioFileNotCreatedError,
    Track,
    TrackNotFoundError,
    download_track,
    search_track,
)
from music_bot.keyboards import (
    MAIN_KEYBOARD,
    admin_back_keyboard,
    admin_keyboard,
    admin_queue_keyboard,
    admin_settings_keyboard,
    admin_user_keyboard,
    broadcast_cancel_keyboard,
    broadcast_confirmation_keyboard,
    flyer_admin_keyboard,
    search_again_keyboard,
)
from music_bot.settings import (
    ADMIN_IDS,
    INLINE_CACHE_CHANNEL_ID,
    MAX_AUDIO_SIZE_BYTES,
)

router = Router()
router.message.outer_middleware(flyer_gate_middleware)
router.callback_query.outer_middleware(flyer_gate_middleware)
router.inline_query.outer_middleware(flyer_gate_middleware)
logger = logging.getLogger(__name__)
INLINE_QUERY_TIMEOUT_SECONDS = 6
INLINE_CACHE_WAIT_SECONDS = 1
MAX_INLINE_CACHE_TASKS = 4
INLINE_CACHE_TASKS: dict[str, asyncio.Task[str]] = {}


class InlineAudioTooLargeError(Exception):
    pass


class BroadcastFlow(StatesGroup):
    waiting_for_message = State()
    confirming = State()
    sending = State()


class AdminFlow(StatesGroup):
    waiting_for_username = State()
    waiting_for_setting = State()


async def _register_user(user: User) -> None:
    await storage.register_user(user.id, user.username, user.full_name)


def _period_starts() -> tuple[tuple[str, float], ...]:
    now = datetime.now().astimezone()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    return (
        ("Сегодня", today.timestamp()),
        ("Эта неделя", week_start.timestamp()),
        ("Этот месяц", month_start.timestamp()),
    )


async def _admin_queue_view(
    callback: CallbackQuery,
    download_queue: DownloadQueue,
    page: int = 0,
) -> None:
    active_jobs, pending_jobs = await download_queue.snapshot()
    page_count = (len(pending_jobs) + 9) // 10
    page = min(max(0, page), max(0, page_count - 1))
    lines = [
        f"Очередь загрузок: активных — {len(active_jobs)}, "
        f"ожидают — {len(pending_jobs)}."
    ]
    for job in active_jobs[:5]:
        lines.append(
            f"\n▶ #{job.request_id} @{job.username or 'без username'}: "
            f"{job.query[:80]}"
        )
    if not active_jobs:
        lines.append("\nАктивных заданий нет.")
    page_jobs = pending_jobs[page * 10 : page * 10 + 10]
    for job in page_jobs:
        priority = "⭐ " if job.user_id in download_queue.priority_user_ids else ""
        lines.append(
            f"\n{priority}⏳ #{job.request_id} "
            f"@{job.username or 'без username'}: {job.query[:80]}"
        )
    if not pending_jobs:
        lines.append("\nОжидающих заданий нет.")
    if page_count > 1:
        lines.append(f"\nСтраница {page + 1} из {page_count}.")
    await _edit_admin_message(
        callback,
        "".join(lines),
        admin_queue_keyboard(page_jobs, page, len(pending_jobs)),
    )


async def _admin_user_view(
    callback: CallbackQuery,
    user_id: int,
) -> None:
    user = await storage.get_user(user_id)
    if user is None:
        await callback.answer("Пользователь не найден.", show_alert=True)
        return
    username = f"@{user['username']}" if user["username"] else "не указан"
    last_request = user.get("last_request")
    last_request_text = (
        datetime.fromtimestamp(last_request).astimezone().strftime("%Y-%m-%d %H:%M")
        if last_request
        else "нет"
    )
    text = (
        f"Пользователь: {user['full_name']}\n"
        f"Username: {username}\n"
        f"ID: {user['user_id']}\n"
        f"Запросов: {user.get('request_count', 0)}\n"
        f"Последний запрос: {last_request_text}\n"
        f"Приоритет: {'включён' if user['priority'] else 'выключен'}\n"
        f"Блокировка: {'включена' if user['is_banned'] else 'выключена'}"
    )
    await _edit_admin_message(
        callback,
        text,
        admin_user_keyboard(
            user_id,
            bool(user["priority"]),
            bool(user["is_banned"]),
        ),
    )


async def _binary_version(name: str) -> str:
    executable = shutil.which(name)
    if executable is None:
        return "не найден"
    try:
        process = await asyncio.create_subprocess_exec(
            executable,
            "-version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await asyncio.wait_for(process.communicate(), timeout=5)
    except (OSError, TimeoutError) as error:
        return f"ошибка проверки ({error})"
    first_line = output.decode(errors="replace").splitlines()
    return first_line[0] if first_line else "версия не определена"


def _package_version(package: str) -> str:
    try:
        return version(package)
    except PackageNotFoundError:
        return "не установлен"


def _inline_track_key(track: Track) -> str:
    cache_identity = f"{track.source}\0{track.url}\0{track.title}\0{track.artist or ''}"
    return hashlib.sha256(cache_identity.encode()).hexdigest()


async def _prepare_inline_audio(bot: Bot, track: Track, track_key: str) -> str:
    if INLINE_CACHE_CHANNEL_ID is None:
        raise RuntimeError("INLINE_CACHE_CHANNEL_ID is not configured.")

    cached_file_id = await storage.get_inline_audio_file_id(track_key)
    if cached_file_id:
        return cached_file_id

    with tempfile.TemporaryDirectory(prefix="telegram_inline_music_") as temp_dir:
        audio_path = await asyncio.to_thread(download_track, track, temp_dir)
        if audio_path.stat().st_size > MAX_AUDIO_SIZE_BYTES:
            raise InlineAudioTooLargeError(
                f"Inline audio exceeds {MAX_AUDIO_SIZE_BYTES} bytes."
            )

        message = await bot.send_audio(
            chat_id=INLINE_CACHE_CHANNEL_ID,
            audio=FSInputFile(audio_path),
            title=track.title[:64],
            performer=track.artist[:64] if track.artist else None,
            caption=(
                f"{track.title} — {track.artist}"
                if track.artist
                else track.title
            ),
        )
        if message.audio is None:
            raise AudioFileNotCreatedError(
                "Telegram did not return an audio file after cache upload."
            )

        file_id = message.audio.file_id
        await storage.save_inline_audio_file_id(track_key, file_id)
        return file_id


def _inline_cache_task_finished(
    track_key: str,
    task: asyncio.Task[str],
) -> None:
    if INLINE_CACHE_TASKS.get(track_key) is task:
        del INLINE_CACHE_TASKS[track_key]
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error(
            "Inline MP3 preparation failed for %s: %s",
            track_key,
            error,
            exc_info=(type(error), error, error.__traceback__),
        )


def _get_or_start_inline_cache_task(
    bot: Bot,
    track: Track,
    track_key: str,
) -> asyncio.Task[str] | None:
    task = INLINE_CACHE_TASKS.get(track_key)
    if task is not None:
        return task
    if len(INLINE_CACHE_TASKS) >= MAX_INLINE_CACHE_TASKS:
        return None

    task = asyncio.create_task(
        _prepare_inline_audio(bot, track, track_key),
        name=f"inline-audio-{track_key[:12]}",
    )
    INLINE_CACHE_TASKS[track_key] = task
    task.add_done_callback(
        lambda completed: _inline_cache_task_finished(track_key, completed)
    )
    return task


async def wait_for_inline_audio_tasks() -> None:
    tasks = list(INLINE_CACHE_TASKS.values())
    if not tasks:
        return
    await asyncio.gather(*tasks, return_exceptions=True)


@router.inline_query()
async def inline_music_search(inline_query: InlineQuery) -> None:
    query = inline_query.query.strip()
    answer_options = {"cache_time": 0, "is_personal": True}
    if len(query) < 2:
        await inline_query.answer([], **answer_options)
        return

    user = inline_query.from_user
    await _register_user(user)
    if await storage.is_user_banned(user.id):
        await inline_query.answer([], **answer_options)
        return
    if not await storage.allow_inline_query(user.id):
        await inline_query.answer([], cache_time=1, is_personal=True)
        return

    if INLINE_CACHE_CHANNEL_ID is None:
        logger.error(
            "Inline search is disabled: set INLINE_CACHE_CHANNEL_ID to a private "
            "Telegram channel where the bot can post audio."
        )
        await inline_query.answer([], **answer_options)
        return

    runtime_settings = await storage.get_runtime_settings()
    try:
        track = await asyncio.wait_for(
            asyncio.to_thread(
                search_track,
                query,
                socket_timeout=2,
                retries=0,
            ),
            timeout=INLINE_QUERY_TIMEOUT_SECONDS,
        )
    except (TrackNotFoundError, yt_dlp.utils.DownloadError, TimeoutError) as error:
        logger.info("Inline music search failed for %r: %s", query, error)
        await inline_query.answer([], **answer_options)
        return

    if track.duration is None or track.duration > (
        runtime_settings["max_duration_minutes"] * 60
    ):
        await inline_query.answer([], **answer_options)
        return

    track_key = _inline_track_key(track)
    try:
        file_id = await storage.get_inline_audio_file_id(track_key)
        if file_id is None:
            task = _get_or_start_inline_cache_task(
                inline_query.bot,
                track,
                track_key,
            )
            if task is None:
                logger.warning("Inline MP3 cache is at capacity.")
                await inline_query.answer([], **answer_options)
                return

            done, _ = await asyncio.wait(
                {task},
                timeout=INLINE_CACHE_WAIT_SECONDS,
            )
            if task not in done:
                result_id = hashlib.sha256(
                    f"{inline_query.id}:{track_key}".encode()
                ).hexdigest()[:32]
                result = InlineQueryResultArticle(
                    id=result_id,
                    title=f"⏳ Готовлю MP3: {track.title}"[:64],
                    description="Нажми кнопку, чтобы проверить готовность.",
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            f"⏳ Готовлю MP3-файл «{track.title[:256]}». "
                            "Нажми кнопку ниже через несколько секунд."
                        )
                    ),
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="🔄 Проверить готовность",
                                    switch_inline_query_current_chat=query,
                                )
                            ]
                        ]
                    ),
                )
                await inline_query.answer([result], **answer_options)
                return
            file_id = task.result()
    except (
        AudioFileNotCreatedError,
        InlineAudioTooLargeError,
        OSError,
        TelegramAPIError,
        TrackNotFoundError,
        yt_dlp.utils.DownloadError,
        aiosqlite.Error,
        RuntimeError,
    ) as error:
        logger.warning("Could not prepare inline MP3 for %r: %s", query, error)
        await inline_query.answer([], **answer_options)
        return

    result_id = hashlib.sha256(
        f"{inline_query.id}:{track_key}".encode()
    ).hexdigest()[:32]
    caption = f"{track.title} — {track.artist}" if track.artist else track.title
    result = InlineQueryResultCachedAudio(
        id=result_id,
        audio_file_id=file_id,
        caption=caption[:1024],
    )
    await inline_query.answer([result], **answer_options)


async def _edit_admin_message(
    callback: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    if isinstance(callback.message, Message):
        await callback.message.edit_text(text, reply_markup=reply_markup)
    else:
        await callback.bot.send_message(
            chat_id=callback.from_user.id,
            text=text,
            reply_markup=reply_markup,
        )


@router.message(CommandStart())
async def start_handler(message: Message) -> None:
    user = message.from_user
    if user:
        await _register_user(user)
    runtime_settings = await storage.get_runtime_settings()
    greeting = f"🎧 Привет, {user.first_name}!\n\n" if user else "🎧 Привет!\n\n"
    await message.answer(
        greeting
        + "Отправь название песни или ссылку на неё — я найду трек "
        "и пришлю аудио.\n\n"
        "Для более точного поиска добавь имя исполнителя.\n"
        f"⏱️ Максимальная длительность — "
        f"{runtime_settings['max_duration_minutes']} минут.",
        reply_markup=MAIN_KEYBOARD,
    )


@router.message(Command("help"))
@router.message(F.text == "ℹ️ Помощь")
async def help_button_handler(message: Message) -> None:
    if message.from_user:
        await _register_user(message.from_user)
    await message.answer(
        "🎵 Отправь название песни и, если знаешь, исполнителя — "
        "или пришли ссылку на трек. Я найду и отправлю аудио.\n"
        "⏱️ Длительность трека можно уточнить командой /start.",
        reply_markup=MAIN_KEYBOARD,
    )


@router.callback_query(F.data == "flyer:check")
async def flyer_check_callback_handler(callback: CallbackQuery) -> None:
    await callback.answer("Подписка подтверждена.")
    chat_id = (
        callback.message.chat.id
        if isinstance(callback.message, Message)
        else callback.from_user.id
    )
    await callback.bot.send_message(
        chat_id=chat_id,
        text="Доступ открыт. Повтори команду или отправь название песни.",
        reply_markup=MAIN_KEYBOARD,
    )


@router.message(F.text == "🎵 Найти песню")
async def search_button_handler(message: Message) -> None:
    if message.from_user:
        await _register_user(message.from_user)
    await message.answer(
        "Напиши название песни или пришли ссылку на трек.",
        reply_markup=MAIN_KEYBOARD,
    )


@router.message(Command("myid"))
async def myid_handler(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    await _register_user(user)
    await message.answer(
        f"Твой Telegram ID: {user.id}\n"
        f"Чтобы получить доступ администратора, добавь в .env:\n"
        f"ADMIN_IDS={user.id}"
    )


@router.message(Command("admin"))
async def admin_handler(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if not user or user.id not in ADMIN_IDS:
        await message.answer("Эта команда доступна только администратору.")
        return

    await state.clear()
    maintenance = await storage.get_maintenance()
    await message.answer(
        "Панель администратора",
        reply_markup=admin_keyboard(maintenance),
    )


def _csv_safe(value: object) -> str:
    text = str(value)
    if text.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _users_csv(users: list[dict]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(
        [
            "telegram_id",
            "username",
            "full_name",
            "first_seen",
            "last_seen",
            "blocked",
            "banned",
            "priority",
        ]
    )
    for user in users:
        writer.writerow(
            [
                user["user_id"],
                _csv_safe(user["username"] or ""),
                _csv_safe(user["full_name"]),
                datetime.fromtimestamp(user["first_seen"]).astimezone().isoformat(),
                datetime.fromtimestamp(user["last_seen"]).astimezone().isoformat(),
                bool(user["is_blocked"]),
                bool(user["is_banned"]),
                bool(user["priority"]),
            ]
        )
    return output.getvalue().encode("utf-8-sig")


async def _send_broadcast(
    bot: Bot,
    source_chat_id: int,
    source_message_id: int,
    recipients: list[int],
    progress_message: Message,
) -> tuple[int, int]:
    sent = 0
    failed = 0
    total = len(recipients)

    for index, user_id in enumerate(recipients, start=1):
        for attempt in range(5):
            try:
                await bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=source_chat_id,
                    message_id=source_message_id,
                )
            except TelegramRetryAfter as error:
                if attempt == 4:
                    logger.error("Rate limit retries exhausted for user %s", user_id)
                    failed += 1
                    break
                await asyncio.sleep(error.retry_after)
            except TelegramForbiddenError:
                await storage.mark_user_blocked(user_id)
                failed += 1
                break
            except TelegramAPIError:
                logger.exception("Broadcast delivery failed for user %s", user_id)
                failed += 1
                break
            else:
                sent += 1
                break

        if index % 20 == 0 or index == total:
            try:
                await progress_message.edit_text(
                    f"Рассылка: {index}/{total}\n"
                    f"Отправлено: {sent}, ошибок: {failed}."
                )
            except TelegramAPIError:
                logger.exception("Could not update broadcast progress message")
        await asyncio.sleep(0.04)

    return sent, failed


@router.callback_query(F.data.startswith("admin:"))
async def admin_callback_handler(
    callback: CallbackQuery,
    state: FSMContext,
    download_queue: DownloadQueue,
) -> None:
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Доступ запрещён.", show_alert=True)
        return

    data = callback.data or ""
    if data == "admin:menu":
        await state.clear()
        maintenance = await storage.get_maintenance()
        await _edit_admin_message(
            callback,
            "Панель администратора",
            admin_keyboard(maintenance),
        )
    elif data in {"admin:flyer", "admin:flyer:refresh"}:
        if not flyer_client.configured:
            text = (
                "Flyer не настроен.\n"
                "Добавь FLYER_API_KEY в переменные окружения и перезапусти бота."
            )
        else:
            try:
                flyer_info = await flyer_client.get_me()
            except FlyerAPIError as error:
                logger.warning("Flyer admin status check failed: %s", error)
                text = f"Не удалось проверить Flyer API: {error}"
            else:
                status = (
                    "активен"
                    if flyer_info.get("status") is True
                    else "неактивен"
                )
                text = (
                    "Интеграция Flyer:\n"
                    f"Статус ключа: {status}\n"
                    f"Тип ключа: {flyer_info.get('type', 'неизвестен')}\n"
                    f"ID бота в сервисе: "
                    f"{flyer_info.get('bot_id', 'не указан')}\n"
                    f"Webhook: "
                    f"{'настроен' if flyer_info.get('webhook') else 'не настроен'}"
                )
        await _edit_admin_message(
            callback,
            text,
            flyer_admin_keyboard(),
        )
    elif data == "admin:flyer:stats":
        lines = ["Статистика решений доступа Flyer (локальная):"]
        for label, since in _period_starts()[:2]:
            stats = await storage.get_flyer_check_stats(since)
            lines.append(
                f"\n{label}: всего {stats['total']}, "
                f"допущено {stats['allowed']}, "
                f"ограничено {stats['blocked']}, "
                f"ошибок API {stats['errors']}"
            )
        lines.append(
            "\nПоложительный результат проверки кешируется на 30 секунд."
        )
        await _edit_admin_message(
            callback,
            "\n".join(lines),
            flyer_admin_keyboard(),
        )
    elif data == "admin:stats":
        lines = ["Статистика запросов:"]
        for label, since in _period_starts():
            stats = await storage.get_stats(since)
            lines.append(
                f"\n{label}: запросов — {stats['total']}, "
                f"отправлено — {stats['sent']}, "
                f"ошибок/отказов — {stats['failed']}, "
                f"пользователей — {stats['users']}"
            )
        await _edit_admin_message(
            callback,
            "\n".join(lines),
            admin_back_keyboard(),
        )
    elif data == "admin:sources":
        lines = ["Статистика источников:"]
        for label, since in _period_starts():
            lines.append(f"\n{label}:")
            source_stats = await storage.get_source_stats(since)
            if not source_stats:
                lines.append(" данных пока нет")
                continue
            for item in source_stats:
                lines.append(
                    f" {item['source']}: найдено {item['total']}, "
                    f"успешно отправлено {item['sent']}"
                )
        await _edit_admin_message(
            callback,
            "\n".join(lines),
            admin_back_keyboard(),
        )
    elif data == "admin:diagnostics":
        diagnostics = await asyncio.gather(
            _binary_version("ffmpeg"),
            _binary_version("ffprobe"),
        )
        await _edit_admin_message(
            callback,
            "Диагностика окружения:\n"
            f"Python: {sys.version.split()[0]}\n"
            f"aiogram: {_package_version('aiogram')}\n"
            f"yt-dlp: {_package_version('yt-dlp')}\n"
            f"FFmpeg: {diagnostics[0]}\n"
            f"FFprobe: {diagnostics[1]}",
            admin_back_keyboard(),
        )
    elif data == "admin:user:lookup":
        await state.clear()
        await state.set_state(AdminFlow.waiting_for_username)
        await _edit_admin_message(
            callback,
            "Отправь username пользователя, например @music_fan.\n"
            "Пользователь должен хотя бы раз запустить бота.",
            admin_back_keyboard(),
        )
    elif data in {"admin:queue", "admin:queue:refresh"}:
        await _admin_queue_view(callback, download_queue)
    elif data.startswith("admin:queue:page:"):
        try:
            page = max(0, int(data.rsplit(":", 1)[1]))
        except ValueError:
            await callback.answer("Некорректная страница.", show_alert=True)
            return
        await _admin_queue_view(callback, download_queue, page)
    elif data.startswith("admin:queue:cancel:"):
        try:
            request_id = int(data.rsplit(":", 1)[1])
        except ValueError:
            await callback.answer("Некорректный номер запроса.", show_alert=True)
            return
        cancelled = await download_queue.cancel_pending(request_id)
        if cancelled:
            await callback.answer("Запрос отменён.")
        else:
            await callback.answer(
                "Запрос уже обрабатывается или отсутствует.",
                show_alert=True,
            )
        await _admin_queue_view(callback, download_queue)
        return
    elif data == "admin:settings":
        settings = await storage.get_runtime_settings()
        await _edit_admin_message(
            callback,
            "Лимиты и защита от спама:\n"
            f"Максимальная длительность: "
            f"{settings['max_duration_minutes']} мин.\n"
            f"Размер ожидающей очереди: "
            f"{settings['max_pending_downloads']} запросов.\n"
            f"Пауза пользователя: "
            f"{settings['spam_cooldown_seconds']} сек.\n"
            f"Запросов от пользователя в час: "
            f"{settings['max_requests_per_hour']}.",
            admin_settings_keyboard(),
        )
    elif data.startswith("admin:setting:"):
        setting_key = data.removeprefix("admin:setting:")
        setting_prompts = {
            "max_duration_minutes": (
                "max_duration_minutes",
                "Введи максимальную длительность трека в минутах (1–60).",
            ),
            "max_pending_downloads": (
                "max_pending_downloads",
                "Введи максимальный размер ожидающей очереди (1–500).",
            ),
            "spam_cooldown_seconds": (
                "spam_cooldown_seconds",
                "Введи паузу между запросами одного пользователя в секундах (0–3600).",
            ),
            "max_requests_per_hour": (
                "max_requests_per_hour",
                "Введи лимит запросов на пользователя в час (1–100).",
            ),
        }
        setting_info = setting_prompts.get(setting_key)
        if setting_info is None:
            await callback.answer("Неизвестный параметр.", show_alert=True)
            return
        await state.clear()
        await state.update_data(setting_key=setting_info[0])
        await state.set_state(AdminFlow.waiting_for_setting)
        await _edit_admin_message(
            callback,
            setting_info[1],
            admin_back_keyboard(),
        )
    elif data == "admin:broadcasts":
        history = await storage.get_broadcast_history()
        lines = ["Последние рассылки:"]
        for item in history:
            sent_at = datetime.fromtimestamp(item["created_at"]).astimezone()
            lines.append(
                f"\n{sent_at:%Y-%m-%d %H:%M} — отправлено {item['sent']}/"
                f"{item['total']}, ошибок {item['failed']} "
                f"(админ {item['admin_id']})"
            )
        if not history:
            lines.append("\nРассылок пока не было.")
        await _edit_admin_message(
            callback,
            "\n".join(lines),
            admin_back_keyboard(),
        )
    elif data.startswith("admin:user:priority:"):
        try:
            _, _, _, raw_user_id, raw_enabled = data.split(":")
            user_id = int(raw_user_id)
            enabled = bool(int(raw_enabled))
        except ValueError:
            await callback.answer("Некорректные данные пользователя.", show_alert=True)
            return
        await storage.set_user_priority(user_id, enabled)
        await download_queue.set_user_priority(user_id, enabled)
        await _admin_user_view(callback, user_id)
    elif data.startswith("admin:user:ban:"):
        try:
            _, _, _, raw_user_id, raw_banned = data.split(":")
            user_id = int(raw_user_id)
            banned = bool(int(raw_banned))
        except ValueError:
            await callback.answer("Некорректные данные пользователя.", show_alert=True)
            return
        if banned and user_id in ADMIN_IDS:
            await callback.answer(
                "Нельзя заблокировать администратора.",
                show_alert=True,
            )
            return
        await storage.set_user_banned(user_id, banned)
        cancelled_count = (
            await download_queue.cancel_user_pending(user_id) if banned else 0
        )
        await _admin_user_view(callback, user_id)
        if banned:
            await callback.answer(
                f"Пользователь заблокирован. Отменено ожидающих запросов: "
                f"{cancelled_count}."
            )
            return
    elif data == "admin:export_users":
        users = await storage.export_users()
        document = BufferedInputFile(
            _users_csv(users),
            filename=f"users_{datetime.now():%Y-%m-%d_%H-%M}.csv",
        )
        chat_id = (
            callback.message.chat.id
            if isinstance(callback.message, Message)
            else callback.from_user.id
        )
        await callback.answer("CSV готов.")
        await callback.bot.send_document(
            chat_id=chat_id,
            document=document,
            caption=f"Пользователей в базе: {len(users)}.",
        )
        return
    elif data == "admin:broadcast":
        await state.clear()
        await state.set_state(BroadcastFlow.waiting_for_message)
        await _edit_admin_message(
            callback,
            "Отправь одним сообщением текст, фото, видео, аудио или документ "
            "для рассылки. Форматирование и подпись к медиа сохранятся.\n"
            "Альбомы пока не поддерживаются. Для отмены нажми кнопку "
            "или отправь /cancel.",
            broadcast_cancel_keyboard(),
        )
    elif data == "admin:broadcast:cancel":
        await state.clear()
        maintenance = await storage.get_maintenance()
        await _edit_admin_message(
            callback,
            "Рассылка отменена.",
            admin_keyboard(maintenance),
        )
    elif data == "admin:broadcast:confirm":
        if await state.get_state() != BroadcastFlow.confirming.state:
            await callback.answer("Нет подготовленной рассылки.", show_alert=True)
            return

        payload = await state.get_data()
        source_chat_id = payload.get("source_chat_id")
        source_message_id = payload.get("source_message_id")
        if not isinstance(source_chat_id, int) or not isinstance(
            source_message_id, int
        ):
            await state.clear()
            await callback.answer("Не удалось прочитать сообщение.", show_alert=True)
            return

        recipients = await storage.broadcast_user_ids()
        await state.set_state(BroadcastFlow.sending)
        await callback.answer("Рассылка запущена.")
        admin_chat_id = (
            callback.message.chat.id
            if isinstance(callback.message, Message)
            else callback.from_user.id
        )
        progress_message = await callback.bot.send_message(
            chat_id=admin_chat_id,
            text=f"Начинаю рассылку для {len(recipients)} пользователей…",
        )
        sent = 0
        failed = 0
        try:
            sent, failed = await _send_broadcast(
                callback.bot,
                source_chat_id,
                source_message_id,
                recipients,
                progress_message,
            )
            await progress_message.edit_text(
                f"Рассылка завершена.\n"
                f"Отправлено: {sent} из {len(recipients)}.\n"
                f"Ошибок: {failed}."
            )
        finally:
            await storage.record_broadcast(
                callback.from_user.id,
                len(recipients),
                sent,
                failed,
            )
            await state.clear()
        return
    elif data == "admin:maintenance":
        maintenance = not await storage.get_maintenance()
        await storage.set_maintenance(maintenance)
        await _edit_admin_message(
            callback,
            "Панель администратора\n"
            f"Режим техработ: {'включён' if maintenance else 'выключен'}.",
            admin_keyboard(maintenance),
        )
    else:
        await callback.answer("Неизвестная команда.", show_alert=True)
        return

    await callback.answer()


@router.message(BroadcastFlow.waiting_for_message)
async def broadcast_message_handler(
    message: Message,
    state: FSMContext,
) -> None:
    user = message.from_user
    if not user or user.id not in ADMIN_IDS:
        await state.clear()
        return

    if message.text == "/cancel":
        await state.clear()
        await message.answer("Создание рассылки отменено.")
        return

    if message.media_group_id:
        await message.answer(
            "Альбомы пока не поддерживаются. Отправь один файл или текст "
            "одним сообщением."
        )
        return

    supported_types = {
        "text",
        "photo",
        "video",
        "audio",
        "document",
        "animation",
        "voice",
        "video_note",
        "sticker",
    }
    if message.content_type not in supported_types:
        await message.answer(
            "Этот тип сообщения нельзя включить в рассылку. "
            "Попробуй текст, фото, видео, аудио или документ."
        )
        return

    try:
        await message.bot.copy_message(
            chat_id=message.chat.id,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
        )
    except TelegramAPIError:
        logger.exception("Could not create broadcast preview")
        await message.answer(
            "Не удалось показать предпросмотр этого сообщения. "
            "Попробуй отправить другой файл."
        )
        return

    await state.update_data(
        source_chat_id=message.chat.id,
        source_message_id=message.message_id,
    )
    await state.set_state(BroadcastFlow.confirming)
    recipient_count = len(await storage.broadcast_user_ids())
    await message.answer(
        "Предпросмотр выше. Рассылка отправит сообщение "
        f"{recipient_count} пользователям, которые не заблокировали бота.\n"
        "Отправить?",
        reply_markup=broadcast_confirmation_keyboard(),
    )


@router.message(AdminFlow.waiting_for_username)
async def admin_username_handler(
    message: Message,
    state: FSMContext,
) -> None:
    user = message.from_user
    if not user or user.id not in ADMIN_IDS:
        await state.clear()
        return
    username = (message.text or "").strip()
    if username == "/cancel":
        await state.clear()
        await message.answer("Поиск пользователя отменён.")
        return

    await state.clear()
    target = await storage.find_user_by_username(username)
    if target is None:
        await message.answer(
            "Пользователь не найден. Он должен запустить бота хотя бы один раз."
        )
        return

    last_request = target.get("last_request")
    last_request_text = (
        datetime.fromtimestamp(last_request).astimezone().strftime("%Y-%m-%d %H:%M")
        if last_request
        else "нет"
    )
    await message.answer(
        f"Пользователь: {target['full_name']}\n"
        f"Username: @{target['username']}\n"
        f"ID: {target['user_id']}\n"
        f"Запросов: {target.get('request_count', 0)}\n"
        f"Последний запрос: {last_request_text}\n"
        f"Приоритет: {'включён' if target['priority'] else 'выключен'}\n"
        f"Блокировка: {'включена' if target['is_banned'] else 'выключена'}",
        reply_markup=admin_user_keyboard(
            target["user_id"],
            bool(target["priority"]),
            bool(target["is_banned"]),
        ),
    )


@router.message(AdminFlow.waiting_for_setting)
async def admin_setting_handler(
    message: Message,
    state: FSMContext,
    download_queue: DownloadQueue,
) -> None:
    user = message.from_user
    if not user or user.id not in ADMIN_IDS:
        await state.clear()
        return
    raw_value = (message.text or "").strip()
    if raw_value == "/cancel":
        await state.clear()
        await message.answer("Изменение отменено.")
        return

    data = await state.get_data()
    setting_key = data.get("setting_key")
    ranges = {
        "max_duration_minutes": (1, 60),
        "max_pending_downloads": (1, 500),
        "spam_cooldown_seconds": (0, 3600),
        "max_requests_per_hour": (1, 100),
    }
    bounds = ranges.get(setting_key)
    try:
        value = int(raw_value)
    except ValueError:
        value = -1
    if bounds is None or not bounds[0] <= value <= bounds[1]:
        await message.answer(
            "Нужно ввести целое число в допустимом диапазоне. "
            "Отмена — /cancel."
        )
        return

    await storage.set_runtime_setting(setting_key, value)
    settings = await storage.get_runtime_settings()
    await download_queue.set_limits(
        max_pending=settings["max_pending_downloads"],
        max_duration_seconds=settings["max_duration_minutes"] * 60,
    )
    await state.clear()
    await message.answer(
        f"Настройка сохранена: {value}.\n"
        "Можно выбрать следующий параметр или открыть /admin.",
        reply_markup=admin_settings_keyboard(),
    )


@router.callback_query(F.data == "user:search")
async def search_again_callback_handler(callback: CallbackQuery) -> None:
    await callback.answer()
    chat_id = (
        callback.message.chat.id
        if isinstance(callback.message, Message)
        else callback.from_user.id
    )
    await callback.bot.send_message(
        chat_id=chat_id,
        text="Напиши название песни или пришли ссылку на трек.",
        reply_markup=MAIN_KEYBOARD,
    )


@router.message(F.text.startswith("/"))
async def unknown_command_handler(message: Message) -> None:
    await message.answer(
        "Неизвестная команда. Используй кнопки ниже или отправь название песни.",
        reply_markup=MAIN_KEYBOARD,
    )


@router.message()
async def song_handler(
    message: Message,
    download_queue: DownloadQueue,
) -> None:
    query = (message.text or "").strip()
    if not query:
        await message.answer("Отправь название песни текстовым сообщением.")
        return

    user = message.from_user
    if not user:
        return

    if await storage.is_user_banned(user.id):
        await message.answer("Тебе запрещено отправлять запросы этому боту.")
        return
    if await storage.get_maintenance() and user.id not in ADMIN_IDS:
        await message.answer("Бот временно на техобслуживании. Попробуй позже.")
        return

    rate_settings = await storage.get_runtime_settings()
    cooldown = rate_settings["spam_cooldown_seconds"]
    hourly_limit = rate_settings["max_requests_per_hour"]
    if user.id in ADMIN_IDS:
        cooldown = 0
        hourly_limit = 10**9
    request_id, retry_after = await storage.try_create_request(
        user.id,
        cooldown,
        hourly_limit,
    )
    if request_id is None:
        if await storage.claim_rate_limit_notice(user.id):
            await message.answer(
                "Слишком часто отправляешь запросы. "
                f"Попробуй снова через {retry_after} сек."
            )
        return

    await _register_user(user)
    status = await message.answer("Ищу...")
    job = DownloadJob(
        chat_id=message.chat.id,
        user_id=user.id,
        username=user.username,
        query=query,
        request_id=request_id,
        status_message_id=status.message_id,
    )
    try:
        await download_queue.enqueue(job)
    except QueueFullError:
        await storage.finish_request(request_id, "queue_full")
        await status.edit_text(
            "Очередь переполнена. Попробуй отправить запрос немного позже.",
            reply_markup=search_again_keyboard(),
        )
        return
    except QueueClosedError:
        await storage.finish_request(request_id, "queue_closed")
        await status.edit_text(
            "Бот перезапускается и временно не принимает запросы. Попробуй позже."
        )
        return


