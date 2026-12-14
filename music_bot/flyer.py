import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from aiogram import BaseMiddleware
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
    TelegramObject,
    User,
)

from music_bot import storage
from music_bot.settings import FLYER_API_KEY

logger = logging.getLogger(__name__)
API_URL = "https://api.flyerhubs.com"
GATE_TEXT = (
    "🎵 Почти готово! Выполни задания ниже — и бот сразу найдёт нужную песню. "
    "После этого нажми «Проверить подписку»."
)
API_ERROR_TEXT = (
    "Не удалось проверить подписку через Flyer. "
    "Попробуй ещё раз позже."
)
TASK_BUTTON_LABELS = {
    "start bot": "➕ Запустить бота",
    "subscribe channel": "➕ Подписаться",
    "give boost": "➕ Голосовать",
    "follow link": "➕ Перейти",
    "perform action": "➕ Выполнить действие",
    "view posts": "➕ Посмотреть публикации",
}
INCOMPLETE_TASK_STATUSES = {"incomplete", "abort"}
SUBSCRIPTION_CACHE_SECONDS = 30


class FlyerAPIError(Exception):
    pass


class FlyerClient:
    def __init__(self, key: str) -> None:
        self.key = key.strip()
        self._session: aiohttp.ClientSession | None = None
        self._allowed_until: dict[int, float] = {}
        self._check_lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.key)

    def cache_allowed(self, user_id: int) -> None:
        self._allowed_until[user_id] = (
            time.monotonic() + SUBSCRIPTION_CACHE_SECONDS
        )

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def _post(self, method: str, params: dict[str, Any] | None = None) -> dict:
        if not self.configured:
            raise FlyerAPIError("FLYER_API_KEY is not configured.")

        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=8)
            )

        payload = {"key": self.key, **(params or {})}
        try:
            async with self._session.post(
                f"{API_URL}/{method}",
                json=payload,
                headers={"Content-Type": "application/json"},
            ) as response:
                response.raise_for_status()
                result = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            raise FlyerAPIError(
                f"Flyer request {method} failed: {type(error).__name__}."
            ) from error

        if not isinstance(result, dict):
            raise FlyerAPIError(f"Flyer request {method} returned invalid JSON.")
        if result.get("error"):
            raise FlyerAPIError(str(result["error"]))
        return result

    async def get_me(self) -> dict:
        return await self._post("get_me")

    async def check_subscription(
        self,
        user_id: int,
        language_code: str | None,
    ) -> bool:
        if not self.configured:
            return True

        now = time.monotonic()
        if self._allowed_until.get(user_id, 0) > now:
            return True

        async with self._check_lock:
            now = time.monotonic()
            if self._allowed_until.get(user_id, 0) > now:
                return True

            params: dict[str, Any] = {"user_id": user_id}
            if language_code:
                params["language_code"] = language_code
            result = await self._post("check", params)
            allowed = result.get("skip")
            if not isinstance(allowed, bool):
                raise FlyerAPIError("Flyer /check response has no boolean 'skip'.")

            if allowed:
                self.cache_allowed(user_id)
            else:
                self._allowed_until.pop(user_id, None)
            return allowed

    async def get_tasks(
        self,
        user_id: int,
        language_code: str | None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"user_id": user_id, "limit": 10}
        if language_code:
            params["language_code"] = language_code
        result = await self._post("get_tasks", params)
        if "result" not in result:
            raise FlyerAPIError("Flyer /get_tasks response has no 'result'.")
        tasks = result.get("result")
        if tasks is None:
            return []
        if not isinstance(tasks, list) or not all(
            isinstance(task, dict) for task in tasks
        ):
            raise FlyerAPIError("Flyer /get_tasks response has invalid 'result'.")
        return tasks


def _task_keyboard(tasks: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for task in tasks:
        if task.get("status") not in INCOMPLETE_TASK_STATUSES:
            continue
        task_type = str(task.get("task") or "").casefold()
        label = TASK_BUTTON_LABELS.get(task_type, "➕ Выполнить задание")
        for link in task.get("links") or []:
            if not isinstance(link, str) or not link.startswith(("https://", "http://")):
                continue
            rows.append([InlineKeyboardButton(text=label, url=link)])
            if len(rows) >= 10:
                break
        if len(rows) >= 10:
            break
    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 Проверить подписку",
                callback_data="flyer:check",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _has_actionable_tasks(tasks: list[dict[str, Any]]) -> bool:
    return any(
        task.get("status") in INCOMPLETE_TASK_STATUSES
        and any(
            isinstance(link, str) and link.startswith(("https://", "http://"))
            for link in task.get("links") or []
        )
        for task in tasks
    )


def _inline_gate_result(
    query: InlineQuery,
    tasks: list[dict[str, Any]],
) -> InlineQueryResultArticle:
    task_buttons = _task_keyboard(tasks).inline_keyboard
    inline_keyboard = [
        [button for button in row if button.url]
        for row in task_buttons
        if any(button.url for button in row)
    ]
    inline_keyboard.append(
        [
            InlineKeyboardButton(
                text="🔄 Проверить подписку",
                switch_inline_query_current_chat=query.query,
            )
        ]
    )
    result_id = hashlib.sha256(
        f"flyer:{query.id}:{query.from_user.id}".encode()
    ).hexdigest()[:32]
    return InlineQueryResultArticle(
        id=result_id,
        title="🎵 Почти готово!",
        description="Выполни задания и нажми кнопку проверки.",
        input_message_content=InputTextMessageContent(
            message_text=GATE_TEXT,
            disable_web_page_preview=True,
        ),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=inline_keyboard),
    )


def _is_help_message(message: Message) -> bool:
    text = (message.text or "").strip()
    if text == "ℹ️ Помощь":
        return True
    command = text.split(maxsplit=1)[0].casefold() if text else ""
    return command == "/help" or command.startswith("/help@")


async def _show_subscription_gate(
    event: Message | CallbackQuery | InlineQuery,
    tasks: list[dict[str, Any]],
) -> None:
    keyboard = _task_keyboard(tasks)
    if isinstance(event, Message):
        await event.answer(GATE_TEXT, reply_markup=keyboard)
    elif isinstance(event, CallbackQuery):
        await event.answer("Сначала выполни задания Flyer.", show_alert=True)
        if isinstance(event.message, Message):
            await event.message.answer(GATE_TEXT, reply_markup=keyboard)
    else:
        await event.answer(
            [_inline_gate_result(event, tasks)],
            cache_time=0,
            is_personal=True,
        )


async def _show_service_error(
    event: Message | CallbackQuery | InlineQuery,
    text: str = API_ERROR_TEXT,
) -> None:
    if isinstance(event, Message):
        await event.answer(text)
    elif isinstance(event, CallbackQuery):
        await event.answer(text, show_alert=True)
    else:
        await event.answer([], cache_time=0, is_personal=True)


async def _stop_after_task_error(
    event: Message | CallbackQuery | InlineQuery,
) -> None:
    if isinstance(event, CallbackQuery):
        await event.answer()
    elif isinstance(event, InlineQuery):
        await event.answer([], cache_time=0, is_personal=True)


class FlyerGateMiddleware(BaseMiddleware):
    def __init__(self, client: FlyerClient) -> None:
        self.client = client

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not self.client.configured:
            return await handler(event, data)

        if isinstance(event, Message) and _is_help_message(event):
            return await handler(event, data)

        user: User | None
        if isinstance(event, Message):
            user = event.from_user
        elif isinstance(event, (CallbackQuery, InlineQuery)):
            user = event.from_user
        else:
            return await handler(event, data)

        if user is None:
            return await handler(event, data)

        try:
            allowed = await self.client.check_subscription(
                user.id,
                user.language_code,
            )
        except FlyerAPIError as error:
            await storage.record_flyer_check("error")
            logger.warning("Flyer subscription check failed: %s", error)
            await _show_service_error(event)
            return None

        if allowed:
            await storage.record_flyer_check("allowed")
            return await handler(event, data)

        try:
            tasks = await self.client.get_tasks(user.id, user.language_code)
        except FlyerAPIError as error:
            logger.warning("Could not load Flyer tasks: %s", error)
            await storage.record_flyer_check("error")
            await _stop_after_task_error(event)
            return None

        if not _has_actionable_tasks(tasks):
            self.client.cache_allowed(user.id)
            await storage.record_flyer_check("allowed")
            return await handler(event, data)

        await storage.record_flyer_check("blocked")
        await _show_subscription_gate(event, tasks)
        return None


flyer_client = FlyerClient(FLYER_API_KEY)
flyer_gate_middleware = FlyerGateMiddleware(flyer_client)
