import unittest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import Chat, InlineQuery, Message, User

from music_bot.flyer import (
    GATE_TEXT,
    FlyerAPIError,
    FlyerClient,
    FlyerGateMiddleware,
)


class FlyerClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_successful_subscription_check_is_cached_briefly(self) -> None:
        client = FlyerClient("test-key")
        with patch.object(
            client,
            "_post",
            new_callable=AsyncMock,
            return_value={"skip": True},
        ) as post:
            self.assertTrue(await client.check_subscription(123, "ru"))
            self.assertTrue(await client.check_subscription(123, "ru"))

        post.assert_awaited_once_with(
            "check",
            {"user_id": 123, "language_code": "ru"},
        )

    async def test_unsubscribed_result_is_not_cached(self) -> None:
        client = FlyerClient("test-key")
        with patch.object(
            client,
            "_post",
            new_callable=AsyncMock,
            return_value={"skip": False},
        ) as post:
            self.assertFalse(await client.check_subscription(123, None))
            self.assertFalse(await client.check_subscription(123, None))

        self.assertEqual(post.await_count, 2)


class FlyerGateMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.client = MagicMock(spec=FlyerClient)
        self.client.configured = True
        self.client.check_subscription = AsyncMock(return_value=False)
        self.client.get_tasks = AsyncMock(
            return_value=[
                {
                    "task": "subscribe channel",
                    "status": "incomplete",
                    "links": ["https://t.me/example_channel"],
                }
            ]
        )
        self.middleware = FlyerGateMiddleware(self.client)
        self.handler = AsyncMock(return_value="handled")
        self.data = {}

    def _message(self, text: str) -> Message:
        message = Message(
            message_id=1,
            date=datetime.now(),
            chat=Chat(id=123, type="private"),
            from_user=User(
                id=123,
                is_bot=False,
                first_name="Listener",
                language_code="ru",
            ),
            text=text,
        )
        return message

    async def test_help_command_bypasses_flyer_check(self) -> None:
        message = self._message("/help")

        result = await self.middleware(self.handler, message, self.data)

        self.assertEqual(result, "handled")
        self.client.check_subscription.assert_not_awaited()
        self.handler.assert_awaited_once_with(message, self.data)

    async def test_allowed_user_reaches_command_handler(self) -> None:
        message = self._message("/start")
        self.client.check_subscription.return_value = True

        with patch(
            "music_bot.flyer.storage.record_flyer_check",
            new_callable=AsyncMock,
        ) as record_check:
            result = await self.middleware(self.handler, message, self.data)

        self.assertEqual(result, "handled")
        self.handler.assert_awaited_once_with(message, self.data)
        record_check.assert_awaited_once_with("allowed")

    async def test_song_message_is_blocked_until_subscription(self) -> None:
        message = self._message("песня исполнитель")
        with (
            patch.object(Message, "answer", new_callable=AsyncMock) as answer,
            patch(
                "music_bot.flyer.storage.record_flyer_check",
                new_callable=AsyncMock,
            ) as record_check,
        ):
            result = await self.middleware(self.handler, message, self.data)

        self.assertIsNone(result)
        self.handler.assert_not_awaited()
        self.client.check_subscription.assert_awaited_once_with(123, "ru")
        self.client.get_tasks.assert_awaited_once_with(123, "ru")
        answer.assert_awaited_once()
        self.assertEqual(answer.await_args.args[0], GATE_TEXT)
        markup = answer.await_args.kwargs["reply_markup"]
        self.assertEqual(
            markup.inline_keyboard[0][0].url,
            "https://t.me/example_channel",
        )
        self.assertEqual(
            markup.inline_keyboard[-1][0].callback_data,
            "flyer:check",
        )
        record_check.assert_awaited_once_with("blocked")

    async def test_empty_task_list_allows_normal_bot_behavior(self) -> None:
        message = self._message("песня исполнитель")
        self.client.get_tasks.return_value = []

        with (
            patch.object(Message, "answer", new_callable=AsyncMock) as answer,
            patch(
                "music_bot.flyer.storage.record_flyer_check",
                new_callable=AsyncMock,
            ) as record_check,
        ):
            result = await self.middleware(self.handler, message, self.data)

        self.assertEqual(result, "handled")
        self.handler.assert_awaited_once_with(message, self.data)
        answer.assert_not_awaited()
        self.client.cache_allowed.assert_called_once_with(123)
        record_check.assert_awaited_once_with("allowed")

    async def test_task_fetch_error_does_not_send_duplicate_user_message(self) -> None:
        message = self._message("песня исполнитель")
        self.client.get_tasks.side_effect = FlyerAPIError(
            "Prohibited method for a bot type"
        )

        with (
            patch.object(Message, "answer", new_callable=AsyncMock) as answer,
            patch(
                "music_bot.flyer.storage.record_flyer_check",
                new_callable=AsyncMock,
            ) as record_check,
        ):
            result = await self.middleware(self.handler, message, self.data)

        self.assertIsNone(result)
        self.handler.assert_not_awaited()
        answer.assert_not_awaited()
        record_check.assert_awaited_once_with("error")

    async def test_api_error_fails_closed_and_is_counted(self) -> None:
        message = self._message("песня")
        self.client.check_subscription.side_effect = FlyerAPIError("unavailable")

        with (
            patch.object(Message, "answer", new_callable=AsyncMock) as answer,
            patch(
                "music_bot.flyer.storage.record_flyer_check",
                new_callable=AsyncMock,
            ) as record_check,
        ):
            result = await self.middleware(self.handler, message, self.data)

        self.assertIsNone(result)
        self.handler.assert_not_awaited()
        answer.assert_awaited_once()
        record_check.assert_awaited_once_with("error")

    async def test_inline_query_denial_returns_subscription_article(self) -> None:
        inline_query = InlineQuery(
            id="query-id",
            from_user=User(id=123, is_bot=False, first_name="Listener"),
            query="song",
            offset="",
        )
        with (
            patch.object(InlineQuery, "answer", new_callable=AsyncMock) as answer,
            patch(
                "music_bot.flyer.storage.record_flyer_check",
                new_callable=AsyncMock,
            ),
        ):
            result = await self.middleware(self.handler, inline_query, self.data)

        self.assertIsNone(result)
        article = answer.await_args.args[0][0]
        self.assertEqual(article.title, "🎵 Почти готово!")
        self.assertEqual(
            article.input_message_content.message_text,
            GATE_TEXT,
        )
        self.assertEqual(
            article.reply_markup.inline_keyboard[0][0].url,
            "https://t.me/example_channel",
        )
        self.assertEqual(
            article.reply_markup.inline_keyboard[-1][0].switch_inline_query_current_chat,
            "song",
        )
        self.handler.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
