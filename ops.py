"""Control Center, Danger Zone (reset and restore), health alerts and daily backup."""
import asyncio
import logging
import shutil
import sqlite3
import time
from contextlib import suppress

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, Message

from bot_control import BotControl, kb, show
from history import HistoryMenu
from media_probe import run
from user_worker import UserWorker

log = logging.getLogger(__name__)
GAPS = [0, 15, 30, 60, 120]  # minutes between published posts
BACK = [("◀️ Control", "ops"), ("🏠 Menu", "menu")]
SCOPES = {"queue": "🧹 Clear queue", "settings": "⚙️ Clear settings", "full": "☢️ Full reset"}
CONFIRM_SECONDS = 60


class Danger(StatesGroup):
    confirm = State()
    restore = State()


class Ops:
    def __init__(self, control: BotControl, worker: UserWorker) -> None:
        self.control, self.worker = control, worker
        self.cfg, self.store = control.cfg, control.store
        self.problems: set[str] = set()
        HistoryMenu(control)
        click, message = control.dp.callback_query.register, control.dp.message.register
        click(self.screen, F.data == "ops")
        click(self.action, F.data.startswith("ops:"))
        click(self.zone, F.data == "dz")
        click(self.ask, F.data.startswith("dz:ask:"))
        click(self.ask_restore, F.data == "dz:restore")
        message(self.confirm, Danger.confirm, F.text)
        message(self.restore, Danger.restore, F.document)

    async def screen(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await state.clear()
        await self._screen(q)

    async def _screen(self, q: CallbackQuery) -> None:
        paused = self.store.setting("paused", 0)
        gap = self.store.setting("gap", 0)
        quota = self.store.setting("quota_until", 0) - time.time()
        counts = self.store.counts()
        waiting = sum(v for k, v in counts.items() if k not in ("published", "skipped"))
        current = self.worker.live.current
        now = "Idle" if not current else (
            f"#{current.job} · {self.worker.progress or current.stage or 'working'}"
            if current.owner == q.from_user.id else "Busy with another admin's post")
        free = shutil.disk_usage(self.cfg.data_dir).free / 1e9
        text = (f"<b>🛠 Control Center</b>\n\nState: {'⏸ Paused' if paused else '▶️ Running'}\n"
                f"Now: {now}\nPost gap: {f'{gap} min' if gap else 'Off'}\nDisk free: {free:.1f} GB")
        if quota > 0:
            text += f"\n⏳ Mega quota wait: {int(quota // 60) + 1} min"
        await show(q, text, kb(
            [("⏸ Pause", "ops:pause"), ("⏹ Stop", "ops:stop"), ("▶️ Resume", "ops:resume")],
            [(f"📥 Waiting: {waiting}", "q:0"), ("🔄 Refresh", "ops")],
            [("🔁 Retry all", "ops:retry"), ("⏱ Change gap", "ops:gap")],
            [("💾 Backup now", "ops:backup")],
            [("⚠️ Danger Zone", "dz")], [("🏠 Menu", "menu")]))

    async def action(self, q: CallbackQuery) -> None:
        verb, note = q.data.split(":")[1], "Done"
        if verb == "pause":
            self.store.set_setting("paused", 1)
            note = "Will pause after the current post"
        elif verb == "stop":
            self.store.set_setting("paused", 1)
            stopped = self.worker.live.stop(q.from_user.id)
            note = "Stopped. The post stays in the queue" if stopped else "Paused"
        elif verb == "resume":
            self.store.set_setting("paused", 0)
            self.store.set_setting("quota_until", 0)
            note = "Resumed"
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
            note = "Backup sent" if await self.backup() else "Backup failed"
        await q.answer(note)
        await self._screen(q)

    # Danger Zone
    async def zone(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await state.clear()
        owner = q.from_user.id in self.cfg.admin_ids
        rows = [[(SCOPES["queue"], "dz:ask:queue")], [(SCOPES["settings"], "dz:ask:settings")],
                [("🗂 Clear history", "hist")]]
        if owner:
            rows += [[(SCOPES["full"], "dz:ask:full")], [("♻️ Restore backup", "dz:restore")]]
        await show(q, "<b>⚠️ Danger Zone</b>\nNothing is deleted until you type RESET.", kb(*rows, BACK))

    async def ask(self, q: CallbackQuery, state: FSMContext) -> None:
        """Show what will be deleted; the second button row toggles the post number."""
        parts = q.data.split(":")
        scope, keep = parts[2], parts[3] != "0" if len(parts) > 3 else True
        if scope == "full" and q.from_user.id not in self.cfg.admin_ids:
            await q.answer("Owners only", show_alert=True)
            return
        await q.answer()
        counts = self.store.counts()
        unpublished = sum(v for k, v in counts.items() if k != "published")
        channels = sum(len(self.store.channels(r)) for r in ("source", "main", "mega"))
        detail = {
            "queue": f"{unpublished} unpublished posts and their files.",
            "settings": f"{channels} channels, bypass targets, footer words and all your settings.",
            "full": "EVERY admin's queue, history, channels and settings, plus the user account "
                    "and Mega logins.",
        }[scope]
        await state.set_state(Danger.confirm)
        await state.update_data(scope=scope, keep=keep, until=time.time() + CONFIRM_SECONDS)
        rows = [] if scope == "queue" else [[(
            f"🔢 Post number: {'Keep' if keep else 'Reset to 1'}", f"dz:ask:{scope}:{int(not keep)}")]]
        await show(q, f"<b>{SCOPES[scope]}</b>\n\nThis deletes {detail}\nA backup is sent to the owners "
                      f"first.\n\nType <b>RESET</b> within {CONFIRM_SECONDS} seconds to confirm.",
                   kb(*rows, [("✖️ Cancel", "dz")]))

    async def _halt(self, owners) -> None:
        """Pause these admins and wait for the running post to stop."""
        for owner in owners:
            self._pause(owner)
        if self.worker.live.current and self.worker.live.current.owner in owners:
            self.worker.live.stop(self.worker.live.current.owner)
            for _ in range(60):
                if not self.worker.live.current:
                    break
                await asyncio.sleep(0.5)

    def _pause(self, owner: int) -> None:
        self.store.set_setting(f"paused:{owner}", 1)

    async def confirm(self, msg: Message, state: FSMContext) -> None:
        data = await state.get_data()
        await state.clear()
        back = kb([("⚠️ Danger Zone", "dz")], BACK)
        if time.time() > data["until"] or msg.text.strip() != "RESET":
            await msg.answer("Cancelled. Nothing was deleted.", reply_markup=back)
            return
        scope, keep, me = data["scope"], data["keep"], msg.from_user.id
        if scope == "full" and me not in self.cfg.admin_ids:
            return
        if not await self.backup():
            await msg.answer("Backup could not be sent, so nothing was deleted.", reply_markup=back)
            return
        was_paused = self.store.setting("paused", 0)
        await self._halt(self.control.admins() if scope == "full" else [me])
        if scope == "queue":
            for number in self.store.wipe_queue():
                shutil.rmtree(self.cfg.data_dir / str(number), ignore_errors=True)
            self.store.set_setting("paused", was_paused)
        elif scope == "settings":
            self.store.wipe_settings(keep)
        else:
            await self._logout()
            self.store.wipe_all(keep)
            for folder in self.cfg.data_dir.iterdir():
                if folder.is_dir():
                    shutil.rmtree(folder, ignore_errors=True)
        await msg.answer(f"✅ {SCOPES[scope]} done", reply_markup=back)

    async def _logout(self) -> None:
        if self.worker.client:
            with suppress(Exception):
                await self.worker.client.log_out()
            self.worker.client = None
        self.worker.session_file.unlink(missing_ok=True)
        with suppress(Exception):
            await run("mega-logout", timeout=60)

    async def ask_restore(self, q: CallbackQuery, state: FSMContext) -> None:
        if q.from_user.id not in self.cfg.admin_ids:
            await q.answer("Owners only", show_alert=True)
            return
        await q.answer()
        await state.set_state(Danger.restore)
        await show(q, "♻️ Send a backup <code>.db</code> file. It replaces ALL current data. "
                      "Posts published after that backup may be posted again.", kb([("✖️ Cancel", "dz")]))

    async def restore(self, msg: Message, state: FSMContext) -> None:
        await state.clear()
        back = kb([("⚠️ Danger Zone", "dz")], BACK)
        if msg.from_user.id not in self.cfg.admin_ids:
            return
        path = self.cfg.data_dir / "restore.db"
        try:
            await self.control.bot.download(msg.document, destination=path)
            if not await self.backup():
                raise RuntimeError("current data could not be backed up")
            await self._halt(self.control.admins())
            self.store.restore(path)
            for owner in self.control.admins():  # nothing runs until each admin taps Resume
                self._pause(owner)
        except (ValueError, sqlite3.DatabaseError):
            await msg.answer("That is not a backup of this bot.", reply_markup=back)
            return
        except Exception as e:
            await msg.answer(f"Restore failed: {type(e).__name__}", reply_markup=back)
            return
        finally:
            path.unlink(missing_ok=True)
        await msg.answer("✅ Restored. Everything is paused; check the queue, then tap Resume.",
                         reply_markup=kb(BACK))

    async def backup(self) -> bool:
        """Send a copy of the database to the owners; True if at least one received it."""
        path = self.cfg.data_dir / f"backup_{time.strftime('%Y%m%d_%H%M%S')}.db"
        target = sqlite3.connect(path)
        self.store.db.backup(target)
        target.close()
        report = ", ".join(f"{k}: {v}" for k, v in self.store.counts().items()) or "queue empty"
        sent = False
        for owner in self.cfg.admin_ids:
            with suppress(Exception):
                await self.control.bot.send_document(
                    owner, FSInputFile(path), caption=f"💾 Backup: {report}"[:1024])
                sent = True
        path.unlink(missing_ok=True)
        if sent:
            self.store.set_setting("last_backup", int(time.time()))
        return sent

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
