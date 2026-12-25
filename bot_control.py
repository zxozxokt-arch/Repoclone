"""aiogram control plane: admin commands, approval cards, Main channel posts."""
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, InputMediaPhoto, Message)

from config import Settings
from models import Job
from router import is_mega
from sanitizer import post_txt
from storage import Storage

log = logging.getLogger(__name__)
EDITABLE = {"awaiting_approval", "pending", "failed"}
HELP = ("/queue\n/retry <id>\n/skip <id>\n/photos <id> 1 3\n/count <id> <n>\n"
        "/link <id> <url>\n/setmain <chat_id>\n/setmega <chat_id>")


class BotControl:
    def __init__(self, cfg: Settings, store: Storage) -> None:
        """Set up dependencies."""
        self.cfg, self.store = cfg, store
        self.bot, self.dp = Bot(cfg.bot_token), Dispatcher()
        self.dp.message.filter(F.from_user.id == cfg.admin_id)
        self.dp.callback_query.filter(F.from_user.id == cfg.admin_id)
        self.dp.message.register(self.command, Command(
            "start", "queue", "retry", "skip", "photos", "count", "link", "setmain", "setmega"))
        self.dp.callback_query.register(self.button)

    async def notify(self, text: str) -> None:
        """Send an admin alert."""
        try:
            await self.bot.send_message(self.cfg.admin_id, text[:4000])
        except Exception:
            log.exception("Alert not delivered")

    async def command(self, msg: Message, command: CommandObject) -> None:
        """Handle admin commands."""
        name, args = command.command, (command.args or "").split()
        if name == "start":
            await msg.answer(HELP)
            return
        if name == "queue":
            await msg.answer(str(self.store.counts() or "Queue is empty"))
            return
        try:
            number = int(args[0])
            if name in ("setmain", "setmega"):
                self.store.set_setting(name[3:], number)
                await msg.answer("Target saved")
                return
            job = self.store.get(number)
            if not job or job.status not in EDITABLE:
                await msg.answer("Job not found or not editable now")
                return
            if name == "retry":
                job.retry()
            elif name == "skip":
                job.status = "skipped"
            elif name == "photos":
                job.selected = [int(x) for x in args[1:] if 0 < int(x) <= len(job.photos)]
            elif name == "count":
                job.selected = list(range(1, min(max(int(args[1]), 0), len(job.photos)) + 1))
            elif name == "link":
                job.resolved_url, job.is_mega_link = args[1], is_mega(args[1])
                job.approved = False
                job.retry()
        except (IndexError, ValueError):
            await msg.answer(HELP)
            return
        self.store.save(job)
        await msg.answer(f"Post {number}: {job.status}, photos {job.selected}")

    async def send_card(self, job: Job) -> None:
        """DM numbered previews followed by the approval buttons."""
        photos = job.photos[:10]
        if len(photos) == 1:
            await self.bot.send_photo(self.cfg.admin_id, FSInputFile(photos[0]), caption="1")
        elif photos:
            await self.bot.send_media_group(self.cfg.admin_id, [
                InputMediaPhoto(media=FSInputFile(p), caption=str(i))
                for i, p in enumerate(photos, 1)])
        n = job.post_number
        rows = [[("Approve", "a"), ("Change Photos", "p")], [("Skip", "s")]]
        if job.is_mega_link:
            rows[1].append(("Route to Mega", "m"))
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t, callback_data=f"{a}:{n}") for t, a in row] for row in rows])
        await self.bot.send_message(
            self.cfg.admin_id, f"{post_txt(job)[:3500]}\nSelected photos: {job.selected}",
            reply_markup=keyboard)

    async def button(self, query: CallbackQuery) -> None:
        """Handle approval buttons."""
        action, number = query.data.split(":")
        job = self.store.get(int(number))
        if not job or job.status != "awaiting_approval":
            await query.answer("Already handled")
            return
        if action == "p":
            await query.answer()
            await self.notify(f"Send: /photos {number} 1 3  (or /count {number} 4)")
            return
        if action == "s":
            job.status = "skipped"
        else:
            job.approved, job.route = True, "mega" if action == "m" else "all"
            job.retry()
        self.store.save(job)
        await query.answer(job.status)

    async def publish_main(self, job: Job, text: str) -> None:
        """Lightweight Main channel post: caption plus post_<n>.txt."""
        n = job.post_number
        caption = f"Post {n}\nPreview: {job.preview_url or 'Pending'}\nLink: {job.resolved_url}"
        await self.bot.send_document(
            self.store.setting("main", self.cfg.main),
            BufferedInputFile(text.encode(), f"post_{n}.txt"), caption=caption[:1024])
