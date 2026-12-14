"""Inbox Manager entrypoint.

    python main.py                 # uses ./config.json
    python main.py path/to/cfg.json
"""
from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

from src.config import load_config
from src.crypto import Cipher
from src.storage import Storage
from src.telegram_bot import build_gate_router, build_router
from src.worker import HeartbeatService, MailWorker, ResendService, StatusRegistry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("inbox_manager")


async def main() -> None:
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else "config.json"
    config = load_config(cfg_path)

    cipher = Cipher(config.base_dir / config.storage.key_path)
    storage = Storage(config.base_dir / config.storage.db_path, cipher)
    config.html_output_dir.mkdir(parents=True, exist_ok=True)

    # Seed admins from config. The FIRST admin claims any mailbox/filter the migration
    # left ownerless, so a previously single-user bot simply becomes that admin's.
    for i, admin_tg in enumerate(config.telegram.admin_ids):
        storage.ensure_admin(admin_tg, claim_orphans=(i == 0))

    status = StatusRegistry()
    bot = Bot(config.telegram.bot_token)
    me = await bot.get_me()
    dp = Dispatcher()
    worker = MailWorker(bot, storage, config, status)
    dp.include_router(
        build_router(storage, config, status, on_accounts_changed=worker.kick,
                     bot_username=me.username)
    )
    # Non-active users (unknown / pending / blocked) fall through to the gate, which
    # runs the approval flow. Must be included AFTER the main router.
    dp.include_router(build_gate_router(storage, config))

    worker_task = asyncio.create_task(worker.run())
    heartbeat = HeartbeatService(bot, storage, config, status)
    heartbeat_task = asyncio.create_task(heartbeat.run())
    resender = ResendService(bot, storage, config)
    resend_task = asyncio.create_task(resender.run())
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="🏠 Главное меню"),
            BotCommand(command="help", description="❓ Помощь"),
            BotCommand(command="status", description="📶 Статус ящиков"),
            BotCommand(command="traffic", description="📊 Трафик"),
        ]
    )
    log.info("Starting bot + mail worker. Allowed users: %s", config.telegram.allowed_user_ids)
    try:
        await dp.start_polling(bot)
    finally:
        worker.stop()
        heartbeat.stop()
        resender.stop()
        worker_task.cancel()
        heartbeat_task.cancel()
        resend_task.cancel()
        storage.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
