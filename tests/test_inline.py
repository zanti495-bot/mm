import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram import Dispatcher
from aiogram.types import (
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    User,
)

from music_bot.handlers import _prepare_inline_audio, inline_music_search, router
from music_bot.music import Track


class InlineModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_inline_cache_uploads_mp3_and_saves_only_telegram_file_id(
        self,
    ) -> None:
        track = Track(
            title="Song",
            artist="Artist",
            duration=180,
            url="https://soundcloud.com/artist/song",
            source="SoundCloud",
        )
        bot = MagicMock()
        uploaded_file_paths: list[Path] = []

        async def send_audio(**kwargs):
            audio_path = kwargs["audio"].path
            self.assertTrue(audio_path.exists())
            self.assertEqual(audio_path.read_bytes(), b"mp3-data")
            uploaded_file_paths.append(audio_path)
            return SimpleNamespace(
                audio=SimpleNamespace(file_id="telegram-file-id")
            )

        bot.send_audio = AsyncMock(side_effect=send_audio)

        def create_mp3(track_arg, directory):
            self.assertEqual(track_arg, track)
            path = Path(directory) / "song.mp3"
            path.write_bytes(b"mp3-data")
            return path

        with (
            patch("music_bot.handlers.INLINE_CACHE_CHANNEL_ID", -1001234567890),
            patch(
                "music_bot.handlers.storage.get_inline_audio_file_id",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "music_bot.handlers.storage.save_inline_audio_file_id",
                new_callable=AsyncMock,
            ) as save_file_id,
            patch(
                "music_bot.handlers.download_track",
                side_effect=create_mp3,
            ),
        ):
            file_id = await _prepare_inline_audio(bot, track, "track-hash")

        self.assertEqual(file_id, "telegram-file-id")
        bot.send_audio.assert_awaited_once()
        save_file_id.assert_awaited_once_with("track-hash", "telegram-file-id")
        self.assertFalse(uploaded_file_paths[0].exists())

    async def test_inline_query_returns_cached_mp3_audio_and_router_accepts_updates(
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
            patch("music_bot.handlers.INLINE_CACHE_CHANNEL_ID", -1001234567890),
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
                "music_bot.handlers.storage.get_inline_audio_file_id",
                new_callable=AsyncMock,
                return_value="telegram-file-id",
            ),
            patch(
                "music_bot.handlers.asyncio.to_thread",
                new_callable=AsyncMock,
                return_value=track,
            ),
        ):
            await inline_music_search(inline_query)

        result = inline_query.answer.await_args.args[0][0]
        self.assertIsInstance(result, InlineQueryResultCachedAudio)
        self.assertEqual(result.audio_file_id, "telegram-file-id")
        self.assertIn("СКАЧАТЬ МУЗЫКУ", result.caption)
        self.assertIn("https://t.me/musicat_bot", result.caption)
        self.assertEqual(result.parse_mode, "HTML")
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
            patch("music_bot.handlers.INLINE_CACHE_CHANNEL_ID", -1001234567890),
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
                return_value=track,
            ),
        ):
            await inline_music_search(inline_query)

        inline_query.answer.assert_awaited_once_with(
            [],
            cache_time=0,
            is_personal=True,
        )

    async def test_inline_query_shows_retry_button_while_mp3_is_preparing(
        self,
    ) -> None:
        inline_query = MagicMock(spec=InlineQuery)
        inline_query.id = "inline-query-id"
        inline_query.query = "Song Artist"
        inline_query.from_user = User(
            id=123,
            is_bot=False,
            first_name="Listener",
        )
        inline_query.answer = AsyncMock()
        track = Track(
            title="Song",
            artist="Artist",
            duration=180,
            url="https://soundcloud.com/artist/song",
            source="SoundCloud",
        )
        preparation_task = asyncio.create_task(asyncio.sleep(60))

        try:
            with (
                patch("music_bot.handlers.INLINE_CACHE_CHANNEL_ID", -1001234567890),
                patch("music_bot.handlers.INLINE_CACHE_WAIT_SECONDS", 0),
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
                    "music_bot.handlers.storage.get_inline_audio_file_id",
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    "music_bot.handlers._get_or_start_inline_cache_task",
                    return_value=preparation_task,
                ),
                patch(
                    "music_bot.handlers.asyncio.to_thread",
                    new_callable=AsyncMock,
                    return_value=track,
                ),
            ):
                await inline_music_search(inline_query)

            result = inline_query.answer.await_args.args[0][0]
            self.assertIsInstance(result, InlineQueryResultArticle)
            self.assertIn("Готовлю MP3", result.title)
            self.assertEqual(
                result.reply_markup.inline_keyboard[0][0].switch_inline_query_current_chat,
                "Song Artist",
            )
        finally:
            preparation_task.cancel()
            await asyncio.gather(preparation_task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
