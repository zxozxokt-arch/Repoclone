"""Control screen, health alerts and the daily backup."""
import asyncio
import logging
import shutil
import sqlite3
import time
from contextlib import suppress

from aiogram import F
from aiogram.types import CallbackQuery, FSInputFile

from bot_control import BotControl, kb, show
from media_probe import run
from user_worker import UserWorker

log = logging.getLogger(__name__)
GAPS = [0, 15, 30, 60, 120]  # minutes between published posts


class Ops:
    def __init__(self, control: BotControl, worker: UserWorker) -> None:
        self.control, self.worker = control, worker
        self.cfg, self.store = control.cfg, control.store
        self.problems: set[str] = set()
        control.dp.callback_query.register(self.screen, F.data == "ops")
        control.dp.callback_query.register(self.action, F.data.startswith("ops:"))

    async def screen(self, q: CallbackQuery) -> None:
        await q.answer()
        await self._screen(q)

    async def _screen(self, q: CallbackQuery) -> None:
        paused = self.store.setting("paused", 0)
        gap = self.store.setting("gap", 0)
        quota = self.store.setting("quota_until", 0) - time.time()
        free = shutil.disk_usage(self.cfg.data_dir).free / 1e9
        text = (f"<b>🛠 Control</b>\n\nState: {'⏸ Paused' if paused else '▶️ Running'}\n"
                f"Now: {self.worker.progress or 'Idle'}\nPost gap: {f'{gap} min' if gap else 'Off'}\n"
                f"Disk free: {free:.1f} GB")
        if quota > 0:
            text += f"\n⏳ Mega quota wait: {int(quota // 60) + 1} min"
        await show(q, text, kb(
            [("▶️ Resume" if paused else "⏸ Pause", "ops:pause"), ("🔁 Retry all", "ops:retry")],
            [("⏱ Change gap", "ops:gap"), ("💾 Backup now", "ops:backup")],
            [("🔄 Refresh", "ops"), ("🏠 Menu", "menu")]))

    async def action(self, q: CallbackQuery) -> None:
        verb, note = q.data.split(":")[1], "Done"
        if verb == "pause":
            paused = 1 - self.store.setting("paused", 0)
            self.store.set_setting("paused", paused)
            if not paused:
                self.store.set_setting("quota_until", 0)
        elif verb == "gap":
            gap = self.store.setting("gap", 0)
            self.store.set_setting("gap", GAPS[(GAPS.index(gap) + 1) % len(GAPS)] if gap in GAPS else 0)
            self.store.set_setting("next_slot", 0)
        elif verb == "retry":
            jobs = [j for j in self.store.open_jobs(1000, 0) if j.status in ("failed", "pending")]
            for job in jobs:
                job.retry()
                self.store.save(job)
            note = f"{len(jobs)} re-queued"
        elif verb == "backup":
            await self.backup()
            note = "Backup sent"
        await q.answer(note)
        await self._screen(q)

    async def backup(self) -> None:
        """Send a copy of the queue database and a short report to the owners."""
        path = self.cfg.data_dir / f"backup_{time.strftime('%Y%m%d')}.db"
        target = sqlite3.connect(path)
        self.store.db.backup(target)
        target.close()
        report = ", ".join(f"{k}: {v}" for k, v in self.store.counts().items()) or "queue empty"
        for owner in self.cfg.admin_ids:
            with suppress(Exception):
                await self.control.bot.send_document(
                    owner, FSInputFile(path), caption=f"💾 Daily report: {report}"[:1024])
        path.unlink(missing_ok=True)
        self.store.set_setting("last_backup", int(time.time()))

    async def _check(self) -> None:
        found = set()
        try:
            if not (self.worker.client and await self.worker.client.get_me()):
                found.add("👤 User account is not connected")
        except Exception:
            found.add("👤 User account is not connected")
        if self.store.get_text("mega_mode", "auto") == "account":
            try:
                await run("mega-whoami", timeout=60)
            except Exception:
                found.add("☁️ Mega is not logged in")
        if shutil.disk_usage(self.cfg.data_dir).free < 5e9:
            found.add("💽 Less than 5 GB of disk space is left")
        for problem in found - self.problems:
            await self.control.notify(f"⚠️ {problem}")
        for problem in self.problems - found:
            await self.control.notify(f"✅ Resolved: {problem}")
        self.problems = found

    async def monitor(self) -> None:
        """Every 10 minutes: health check, plus one backup a day."""
        while True:
            try:
                await self._check()
                if time.time() - self.store.setting("last_backup", 0) >= 86400:
                    await self.backup()
            except Exception:
                log.exception("Monitor failed")
            await asyncio.sleep(600)
