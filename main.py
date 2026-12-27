"""Entry point: run the user worker and the control bot together."""
import asyncio
import json
import logging

from aiogram.types import BotCommand

import config
from accounts import Accounts
from bot_control import BotControl
from manage import Manage
from ops import Ops
from panel import Panel
from models import OWNER
from storage import Storage
from user_worker import UserWorker


class JsonFormatter(logging.Formatter):
    """One JSON object per log line."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {"time": self.formatTime(record), "level": record.levelname,
                 "logger": record.name, "message": record.getMessage()}
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return json.dumps(entry)


async def main() -> None:
    """Start all services."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    cfg = config.load()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    store = Storage(cfg.data_dir / "queue.db")
    store.migrate(cfg.admin_ids[0])
    OWNER.set(cfg.admin_ids[0])  # .env channels are imported for the primary owner
    control = BotControl(cfg, store)
    worker = UserWorker(cfg, store, control)
    Accounts(control, worker)
    Panel(control)
    Manage(control, worker)
    ops = Ops(control, worker)
    await control.bot.set_my_commands([BotCommand(command="start", description="Open dashboard")])
    await worker.start()
    OWNER.set(None)
    tasks = [asyncio.create_task(worker.run()), asyncio.create_task(ops.monitor()),
             asyncio.create_task(control.dp.start_polling(control.bot))]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    await worker.stop()
    for task in done:
        task.result()


if __name__ == "__main__":
    asyncio.run(main())
