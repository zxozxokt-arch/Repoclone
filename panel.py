"""Button screens for the queue, post actions and channel settings."""
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, KeyboardButton, KeyboardButtonRequestChat, Message,
                           ReplyKeyboardMarkup, ReplyKeyboardRemove)

from bot_control import EDITABLE, STATUS, BotControl, job_view, kb, show
from models import Job
from router import is_mega

CANCEL = "✖️ Cancel"


class Link(StatesGroup):
    url = State()


def picker(job: Job):
    """Toggle buttons for the preview photos."""
    n = job.post_number
    buttons = [(f"{'✅' if i in job.selected else '▫️'} {i}", f"p:{n}:{i}")
               for i in range(1, min(len(job.photos), 10) + 1)]
    return kb(*[buttons[i:i + 5] for i in range(0, len(buttons), 5)], [("✔️ Done", f"j:{n}")])


class Panel:
    def __init__(self, control: BotControl) -> None:
        """Register the screens."""
        self.cfg, self.store = control.cfg, control.store
        on_click, on_message = control.dp.callback_query.register, control.dp.message.register
        on_click(self.queue, F.data.startswith("q:"))
        on_click(self.job, F.data.startswith("j:"))
        on_click(self.act, F.data.startswith("a:"))
        on_click(self.pick, F.data.startswith("p:"))
        on_click(self.channels, F.data == "ch")
        on_click(self.choose, F.data.startswith("ch:"))
        on_message(self.shared, F.chat_shared)
        on_message(self.close_picker, F.text == CANCEL)
        on_message(self.on_link, Link.url, F.text)

    async def queue(self, q: CallbackQuery) -> None:
        await q.answer()
        page = int(q.data.split(":")[1])
        jobs = self.store.open_jobs(9, page * 8)
        rows = [[(f"{STATUS[j.status].split()[0]} Post {j.post_number} · "
                  f"{(j.text.splitlines() or ['No text'])[0][:30]}", f"j:{j.post_number}")]
                for j in jobs[:8]]
        nav = ([("◀️ Previous", f"q:{page - 1}")] if page else []) + (
            [("Next ▶️", f"q:{page + 1}")] if len(jobs) > 8 else [])
        title = "<b>📥 Queue</b>\nTap a post to review." if jobs else "<b>📥 Queue</b>\nAll clear ✨"
        await show(q, title, kb(*rows, nav, [("🔄 Refresh", f"q:{page}"), ("🏠 Menu", "menu")]))

    async def job(self, q: CallbackQuery) -> None:
        await q.answer()
        job = self.store.get(int(q.data.split(":")[1]))
        if job:
            await show(q, *job_view(job))

    async def act(self, q: CallbackQuery, state: FSMContext) -> None:
        _, verb, number = q.data.split(":")
        job = self.store.get(int(number))
        if not job or job.status not in EDITABLE:
            await q.answer("Already handled")
            return
        if verb == "photos":
            await q.answer("Tap to select" if job.photos else "No photos for this post")
            if job.photos:
                await q.message.edit_reply_markup(reply_markup=picker(job))
            return
        if verb == "link":
            await q.answer()
            await state.set_state(Link.url)
            await state.update_data(number=job.post_number)
            await show(q, f"🔗 Send the link for post {number}", kb([(CANCEL, "menu")]))
            return
        if verb in ("approve", "mega"):
            if job.status != "awaiting_approval":
                await q.answer("Not ready for approval")
                return
            job.approved, job.route = True, "mega" if verb == "mega" else "all"
            job.retry()
        elif verb == "retry":
            job.retry()
        elif verb == "skip":
            job.status = "skipped"
        self.store.save(job)
        await q.answer("Done")
        await show(q, *job_view(job))

    async def pick(self, q: CallbackQuery) -> None:
        _, number, index = q.data.split(":")
        job = self.store.get(int(number))
        if not job or job.status not in EDITABLE:
            await q.answer("Already handled")
            return
        job.selected = sorted(set(job.selected) ^ {int(index)})
        self.store.save(job)
        await q.answer()
        await q.message.edit_reply_markup(reply_markup=picker(job))

    async def on_link(self, msg: Message, state: FSMContext) -> None:
        url = msg.text.strip()
        if not url.startswith(("https://", "http://")):
            await msg.answer("That is not a link. Send it again.", reply_markup=kb([(CANCEL, "menu")]))
            return
        job = self.store.get((await state.get_data())["number"])
        await state.clear()
        if job and job.status in EDITABLE:
            job.resolved_url, job.is_mega_link, job.approved = url, is_mega(url), False
            job.retry()
            self.store.save(job)
        await msg.answer("✅ Link saved", reply_markup=kb([("📥 Queue", "q:0"), ("🏠 Menu", "menu")]))

    async def channels(self, q: CallbackQuery) -> None:
        await q.answer()
        main = self.store.setting("main", self.cfg.main)
        mega = self.store.setting("mega", self.cfg.mega)
        await show(q, f"<b>⚙️ Channels</b>\n\n📢 Main: <code>{main}</code>\n☁️ Mega: <code>{mega}</code>",
                   kb([("📢 Change Main", "ch:1"), ("☁️ Change Mega", "ch:2")], [("🏠 Menu", "menu")]))

    async def choose(self, q: CallbackQuery) -> None:
        """Open Telegram's native channel picker."""
        await q.answer()
        request = KeyboardButtonRequestChat(request_id=int(q.data[3:]), chat_is_channel=True)
        await q.message.answer("Choose a channel", reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="📋 Select channel", request_chat=request)],
                      [KeyboardButton(text=CANCEL)]],
            resize_keyboard=True, one_time_keyboard=True))

    async def shared(self, msg: Message) -> None:
        name = "main" if msg.chat_shared.request_id == 1 else "mega"
        self.store.set_setting(name, msg.chat_shared.chat_id)
        await msg.answer("✅ Channel saved", reply_markup=ReplyKeyboardRemove())
        await msg.answer("Continue:", reply_markup=kb([("⚙️ Channels", "ch"), ("🏠 Menu", "menu")]))

    async def close_picker(self, msg: Message) -> None:
        await msg.answer("Cancelled", reply_markup=ReplyKeyboardRemove())
