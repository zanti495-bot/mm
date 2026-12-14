import asyncio
import logging

import static_ffmpeg
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage

from music_bot.download_queue import DownloadQueue
from music_bot.flyer import flyer_client
from music_bot.handlers import router, wait_for_inline_audio_tasks
from music_bot.settings import BOT_TOKEN
from music_bot.storage import get_priority_user_ids, get_runtime_settings, initialize


async def main() -> None:
    if not BOT_TOKEN or BOT_TOKEN == "PASTE_YOUR_TELEGRAM_BOT_TOKEN_HERE":
        raise RuntimeError("Укажи токен бота в переменной BOT_TOKEN файла .env.")

    await asyncio.to_thread(static_ffmpeg.add_paths, weak=True)
    await initialize()
    bot = Bot(token=BOT_TOKEN)
    runtime_settings = await get_runtime_settings()
    download_queue = DownloadQueue(
        bot,
        max_pending=runtime_settings["max_pending_downloads"],
        max_duration_seconds=runtime_settings["max_duration_minutes"] * 60,
        priority_user_ids=await get_priority_user_ids(),
    )
    download_queue.start()
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(router)
    dispatcher["download_queue"] = download_queue
    try:
        await dispatcher.start_polling(bot, close_bot_session=False)
    finally:
        await download_queue.stop()
        await wait_for_inline_audio_tasks()
        await flyer_client.close()
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    asyncio.run(main())
