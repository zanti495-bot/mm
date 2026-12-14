import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import aiosqlite

from music_bot import storage


class StorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "test.sqlite3"
        self.database_patch = patch.object(storage, "DATABASE_PATH", self.database_path)
        self.database_patch.start()
        self.addCleanup(self.database_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)
        await storage.initialize()

    async def test_rate_limit_enforces_cooldown_and_hourly_quota(self) -> None:
        await storage.register_user(101, "listener", "Listener")
        first_id, retry_after = await storage.try_create_request(101, 15, 2)

        self.assertIsNotNone(first_id)
        self.assertEqual(retry_after, 0)

        limited_id, retry_after = await storage.try_create_request(101, 15, 2)
        self.assertIsNone(limited_id)
        self.assertGreater(retry_after, 0)

        second_id, retry_after = await storage.try_create_request(101, 0, 2)
        self.assertIsNotNone(second_id)
        self.assertEqual(retry_after, 0)

        limited_id, retry_after = await storage.try_create_request(101, 0, 2)
        self.assertIsNone(limited_id)
        self.assertGreater(retry_after, 0)

        self.assertTrue(await storage.claim_rate_limit_notice(101))
        self.assertFalse(await storage.claim_rate_limit_notice(101))

        assert first_id is not None
        await storage.set_request_source(first_id, "SoundCloud")
        source_stats = await storage.get_source_stats(time.time() - 3600)
        self.assertIn(
            "SoundCloud",
            {item["source"] for item in source_stats},
        )

        await storage.record_broadcast(999, total=4, sent=3, failed=1)
        history = await storage.get_broadcast_history()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["sent"], 3)

    async def test_user_flags_and_runtime_settings_are_persistent(self) -> None:
        await storage.register_user(202, "priority_user", "Priority User")
        await storage.set_user_priority(202, True)
        await storage.set_user_banned(202, True)
        await storage.set_runtime_setting("spam_cooldown_seconds", 30)

        user = await storage.find_user_by_username("@PRIORITY_USER")
        self.assertIsNotNone(user)
        assert user is not None
        self.assertEqual(user["priority"], 1)
        self.assertEqual(user["is_banned"], 1)
        self.assertEqual((await storage.get_runtime_settings())["spam_cooldown_seconds"], 30)
        self.assertEqual(await storage.get_priority_user_ids(), {202})

    async def test_inline_queries_have_separate_rate_limit(self) -> None:
        self.assertTrue(await storage.allow_inline_query(505))
        self.assertFalse(await storage.allow_inline_query(505))
        self.assertTrue(await storage.allow_inline_query(506))

    async def test_inline_audio_file_id_is_persisted(self) -> None:
        self.assertIsNone(await storage.get_inline_audio_file_id("track-hash"))

        await storage.save_inline_audio_file_id("track-hash", "telegram-file-id")

        self.assertEqual(
            await storage.get_inline_audio_file_id("track-hash"),
            "telegram-file-id",
        )

    async def test_flyer_check_events_are_aggregated_without_user_ids(self) -> None:
        await storage.record_flyer_check("allowed")
        await storage.record_flyer_check("blocked")
        await storage.record_flyer_check("error")

        stats = await storage.get_flyer_check_stats(time.time() - 10)

        self.assertEqual(
            stats,
            {"total": 3, "allowed": 1, "blocked": 1, "errors": 1},
        )

    async def test_concurrent_messages_cannot_bypass_spam_cooldown(self) -> None:
        await storage.register_user(303, "rapid_listener", "Rapid Listener")
        results = await asyncio.gather(
            *(
                storage.try_create_request(
                    303,
                    cooldown_seconds=15,
                    max_requests_per_hour=10,
                )
                for _ in range(8)
            )
        )

        accepted = [request_id for request_id, _ in results if request_id is not None]
        self.assertEqual(len(accepted), 1)

    async def test_initialize_migrates_existing_sqlite_schema(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            legacy_path = Path(folder) / "legacy.sqlite3"
            async with aiosqlite.connect(legacy_path) as database:
                await database.executescript(
                    """
                    CREATE TABLE users (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        full_name TEXT NOT NULL,
                        first_seen REAL NOT NULL,
                        last_seen REAL NOT NULL,
                        is_blocked INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE requests (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        created_at REAL NOT NULL
                    );
                    CREATE TABLE settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
            with patch.object(storage, "DATABASE_PATH", legacy_path):
                await storage.initialize()
                await storage.initialize()
                await storage.register_user(404, "legacy_user", "Legacy User")
                user = await storage.get_user(404)
                self.assertIsNotNone(user)
                assert user is not None
                self.assertEqual(user["is_banned"], 0)
                self.assertEqual(user["priority"], 0)
                self.assertEqual(
                    (await storage.get_runtime_settings())["max_pending_downloads"],
                    50,
                )


if __name__ == "__main__":
    unittest.main()
