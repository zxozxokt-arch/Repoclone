"""aiogram control plane: shared UI helpers, alerts, approval cards, Main channel posts."""
import html
import json
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, InputMediaPhoto, LinkPreviewOptions, Message)

from config import Settings
from models import OWNER, Job
from sanitizer import post_txt
from storage import Storage

log = logging.getLogger(__name__)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
EDITABLE = {"awaiting_approval", "pending", "failed"}
STATUS = {"new": "⚙️ Processing", "awaiting_approval": "🕓 Awaiting approval",
          "approved": "🚀 Publishing", "published": "✅ Published", "skipped": "⏭ Skipped",
          "pending": "⚠️ Pending", "failed": "❌ Failed"}


def kb(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    """Build an inline keyboard from rows of (label, callback_data)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows if row])


async def show(query: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    """Redraw the current screen in place."""
    try:
        await query.message.edit_text(text, reply_markup=markup, parse_mode="HTML",
                                      link_preview_options=NO_PREVIEW)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


def job_view(job: Job, status: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    """Post detail screen with the actions allowed in its status."""
    status, n = status or job.status, job.post_number
    text = (f"<b>📦 Queue #{n}</b>\n{STATUS[status]}\n\n"
            f"🔎 Preview: {html.escape(job.preview_url or 'Pending')}\n"
            f"🔗 Link: {html.escape(job.resolved_url or 'Pending')}\n"
            f"🖼 Photos: {len(job.selected)} of {len(job.photos)} selected\n\n"
            f"<blockquote expandable>{html.escape(job.text[:2000] or 'Pending')}</blockquote>")
    if job.error:
        text += f"\n⚠️ {html.escape(job.error)}"
    rows: list[list[tuple[str, str]]] = []
    if status == "awaiting_approval" and job.repeat_of:
        text = f"♻️ <b>REPEAT: already published as Post {job.repeat_of}</b>\n\n{text}"
        rows.append([(f"♻️ Repost as #{job.repeat_of}", f"a:reold:{n}")])
        rows.append([("♻️ Repost with new number", f"a:renew:{n}")])
    elif status == "awaiting_approval":
        first = [("✅ Approve", f"a:approve:{n}")]
        if job.is_mega_link:
            first.append(("☁️ Mega only", f"a:mega:{n}"))
        rows.append(first)
    elif status in EDITABLE:
        rows.append([("🔁 Retry", f"a:retry:{n}")])
    if status in EDITABLE:
        rows.append([("🖼 Photos", f"a:photos:{n}"), ("🔗 Set link", f"a:link:{n}")])
        rows.append([("⏭ Skip", f"a:skip:{n}")])
    rows.append([("📥 Queue", "q:0"), ("🏠 Menu", "menu")])
    return text, kb(*rows)


class BotControl:
    def __init__(self, cfg: Settings, store: Storage) -> None:
        """Set up the bot and restrict it to the admin's private chat."""
        self.cfg, self.store = cfg, store
        self.bot, self.dp = Bot(cfg.bot_token), Dispatcher()
        self.dp.message.outer_middleware(self._scope)
        self.dp.callback_query.outer_middleware(self._scope)
        self.dp.message.filter(self._is_admin, F.chat.type == "private")
        self.dp.callback_query.filter(self._is_admin)

    async def _scope(self, handler, event, data):
        """Scope this update to the sender; shared accounts are for owners only."""
        OWNER.set(event.from_user.id)
        button = getattr(event, "data", None) or ""
        if button.startswith(("acc", "mega", "k:", "ops:backup")) and event.from_user.id not in self.cfg.admin_ids:
            return await event.answer("Owners only", show_alert=True)
        return await handler(event, data)

    async def _is_admin(self, event: Message | CallbackQuery) -> bool:
        """Async, so aiogram runs it on the event loop thread that owns SQLite."""
        return event.from_user.id in self.admins()

    def admins(self) -> set[int]:
        """Owners from .env plus admins added in the bot."""
        return set(self.cfg.admin_ids) | set(json.loads(self.store.get_text("admins", "[]")))

    async def notify(self, text: str) -> None:
        """Alert every admin."""
        for admin in [OWNER.get()] if OWNER.get() else self.cfg.admin_ids:
            try:
                await self.bot.send_message(admin, text[:4000], reply_markup=kb(
                    [("📥 Queue", "q:0"), ("🏠 Menu", "menu")]))
            except Exception:
                log.exception("Alert not delivered")

    async def _card(self, admin: int, job: Job) -> None:
        photos = job.photos[:10]
        if len(photos) == 1:
            await self.bot.send_photo(admin, FSInputFile(photos[0]), caption="1")
        elif photos:
            await self.bot.send_media_group(admin, [
                InputMediaPhoto(media=FSInputFile(p), caption=str(i))
                for i, p in enumerate(photos, 1)])
        text, markup = job_view(job, "awaiting_approval")
        await self.bot.send_message(admin, text, reply_markup=markup,
                                    parse_mode="HTML", link_preview_options=NO_PREVIEW)

    async def send_card(self, job: Job) -> None:
        """Send the approval screen to the admin who owns the job."""
        await self._card(job.owner, job)

    async def publish_main(self, job: Job, text: str, target: int, n: int) -> None:
        """Lightweight Main channel post: caption plus post_<n>.txt."""
        caption = f"Post {n}\nPreview: {job.preview_url or 'Pending'}\nLink: {job.resolved_url}"
        await self.bot.send_document(
            target, BufferedInputFile(text.encode(), f"post_{n}.txt"), caption=caption[:1024])
