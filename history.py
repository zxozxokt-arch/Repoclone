"""Clear publish history so chosen posts can be fetched again."""
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from bot_control import BotControl, kb, show

BACK = [("◀️ History", "hist"), ("🏠 Menu", "menu")]


class History(StatesGroup):
    number = State()


class HistoryMenu:
    def __init__(self, control: BotControl) -> None:
        self.store = control.store
        click, message = control.dp.callback_query.register, control.dp.message.register
        click(self.menu, F.data == "hist")
        click(self.choose, F.data.startswith("hist:pick:"))
        click(self.ask_number, F.data == "hist:num")
        click(self.clear, F.data.startswith("hist:yes:"))
        message(self.on_number, History.number, F.text)

    def _select(self, spec: str) -> list:
        """spec: n<count>, p<post number> or all."""
        if spec == "all":
            return self.store.published()
        if spec[0] == "n":
            return self.store.published(limit=int(spec[1:]))
        return self.store.published(number=int(spec[1:]))

    def _confirm(self, spec: str):
        jobs = self._select(spec)
        if not jobs:
            return "Nothing in history for that.", kb(BACK)
        names = ", ".join(str(j.number or j.post_number) for j in jobs[:30])
        text = (f"<b>Clear history of {len(jobs)} post(s)?</b>\nPost: {names}\n\n"
                "Nothing is sent now and channel posts are not deleted. If fetched again, "
                "each one is marked REPEAT and waits for your approval.")
        return text, kb([("✖️ No", "hist")], [("✅ Yes, clear", f"hist:yes:{spec}")])

    async def menu(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await state.clear()
        await show(q, f"<b>🗂 Clear history</b>\nPublished posts remembered: {len(self.store.published())}",
                   kb([(f"Last {n}", f"hist:pick:n{n}") for n in (5, 10, 20)],
                      [("🔢 By post number", "hist:num"), ("Everything", "hist:pick:all")],
                      [("⚠️ Danger Zone", "dz"), ("🏠 Menu", "menu")]))

    async def choose(self, q: CallbackQuery) -> None:
        await q.answer()
        await show(q, *self._confirm(q.data.split(":")[2]))

    async def ask_number(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await state.set_state(History.number)
        await show(q, "Send the post number.", kb([("✖️ Cancel", "hist")]))

    async def on_number(self, msg: Message, state: FSMContext) -> None:
        await state.clear()
        text = msg.text.strip()
        if not text.isdecimal():
            await msg.answer("That is not a number.", reply_markup=kb(BACK))
            return
        reply, markup = self._confirm(f"p{text}")
        await msg.answer(reply, reply_markup=markup, parse_mode="HTML")

    async def clear(self, q: CallbackQuery) -> None:
        count = self.store.clear_history([j.post_number for j in self._select(q.data.split(":")[2])])
        await q.answer("Cleared")
        await show(q, f"✅ History cleared for {count} post(s).", kb([("⏮ Fetch old posts", "fetch")], BACK))
