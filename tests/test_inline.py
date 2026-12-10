import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram import Dispatcher
from aiogram.types import InlineQuery, InlineQueryResultAudio, User

from music_bot.handlers import inline_music_search, router
from music_bot.music import Track


class InlineModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_inline_query_returns_audio_and_router_accepts_inline_updates(
        self,
    ) -> None:
        inline_query = MagicMock(spec=InlineQuery)
        inline_query.id = "inline-query-id"
        inline_query.query = "Song Artist"
        inline_query.from_user = User(
            id=123,
            is_bot=False,
            first_name="Listener",
            username="listener",
        )
        inline_query.answer = AsyncMock()
        track = Track(
            title="Song",
            artist="Artist",
            duration=180,
            url="https://soundcloud.com/artist/song",
            source="SoundCloud",
        )
        dispatcher = Dispatcher()
        dispatcher.include_router(router)

        with (
            patch("music_bot.handlers._register_user", new_callable=AsyncMock),
            patch(
                "music_bot.handlers.storage.is_user_banned",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "music_bot.handlers.storage.allow_inline_query",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "music_bot.handlers.storage.get_runtime_settings",
                new_callable=AsyncMock,
                return_value={"max_duration_minutes": 10},
            ),
            patch(
                "music_bot.handlers.asyncio.to_thread",
                new_callable=AsyncMock,
                return_value=(track, "https://cdn.soundcloud.com/song.mp3"),
            ),
        ):
            await inline_music_search(inline_query)

        result = inline_query.answer.await_args.args[0][0]
        self.assertIsInstance(result, InlineQueryResultAudio)
        self.assertEqual(result.title, "Song")
        self.assertEqual(result.audio_duration, 180)
        self.assertIn("inline_query", dispatcher.resolve_used_update_types())

    async def test_inline_query_does_not_return_tracks_over_configured_limit(self) -> None:
        inline_query = MagicMock(spec=InlineQuery)
        inline_query.id = "inline-query-id"
        inline_query.query = "Long Song"
        inline_query.from_user = User(
            id=123,
            is_bot=False,
            first_name="Listener",
        )
        inline_query.answer = AsyncMock()
        track = Track(
            title="Long Song",
            artist="Artist",
            duration=601,
            url="https://soundcloud.com/artist/song",
            source="SoundCloud",
        )

        with (
            patch("music_bot.handlers._register_user", new_callable=AsyncMock),
            patch(
                "music_bot.handlers.storage.is_user_banned",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "music_bot.handlers.storage.allow_inline_query",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "music_bot.handlers.storage.get_runtime_settings",
                new_callable=AsyncMock,
                return_value={"max_duration_minutes": 10},
            ),
            patch(
                "music_bot.handlers.asyncio.to_thread",
                new_callable=AsyncMock,
                return_value=(track, "https://cdn.soundcloud.com/song.mp3"),
            ),
        ):
            await inline_music_search(inline_query)

        inline_query.answer.assert_awaited_once_with(
            [],
            cache_time=0,
            is_personal=True,
        )


if __name__ == "__main__":
    unittest.main()
