"""Button screens for channels, settings and admins."""
import json

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, KeyboardButton, KeyboardButtonRequestChat,
                           KeyboardButtonRequestUsers, Message, ReplyKeyboardMarkup,
                           ReplyKeyboardRemove)

from bot_control import BotControl, kb, show
from user_worker import UserWorker

ROLES = {"source": "📥 Source", "main": "📢 Main", "mega": "☁️ Mega"}
CANCEL = "✖️ Cancel"
BACK = [("🏠 Menu", "menu")]


class Add(StatesGroup):
    word = State()
    resolver = State()
    count = State()
    number = State()


def picker(button: KeyboardButton) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[button], [KeyboardButton(text=CANCEL)]],
                               resize_keyboard=True, one_time_keyboard=True)


class Manage:
    def __init__(self, control: BotControl, worker: UserWorker) -> None:
        """Register the screens and import channels from .env once."""
        self.control, self.worker = control, worker
        self.cfg, self.store = control.cfg, control.store
        self.seen: dict[int, tuple] = {}  # admin -> (source, count, published job IDs)
        if not self.store.setting("seeded", 0):
            for role, chat in (("source", self.cfg.source),
                               ("main", self.store.setting("main", self.cfg.main)),
                               ("mega", self.store.setting("mega", self.cfg.mega))):
                if chat:
                    self.store.add_channel(role, chat, str(chat))
            self.store.set_setting("seeded", 1)
        click, message = control.dp.callback_query.register, control.dp.message.register
        click(self.fetch_menu, F.data == "fetch")
        click(self.fetch_source, F.data.startswith("fsrc:"))
        click(self.fetch_run, F.data.startswith("fn:"))
        click(self.fetch_custom, F.data.startswith("fcustom:"))
        message(self.on_count, Add.count, F.text)
        click(self.channels, F.data == "ch")
        click(self.again, F.data.startswith("again:"))
        click(self.role, F.data.startswith("role:"))
        click(self.add, F.data.startswith("add:"))
        click(self.remove, F.data.startswith("del:"))
        click(self.settings, F.data == "set")
        click(self.toggle, F.data.startswith("tog:"))
        click(self.count, F.data.startswith("cnt:"))
        click(self.words, F.data == "words")
        click(self.delete_word, F.data.startswith("wdel:"))
        click(self.ask_text, F.data.in_({"word:add", "res:set", "num:set"}))
        click(self.resolvers, F.data == "res")
        click(self.delete_resolver, F.data.startswith("rdel:"))
        message(self.on_number, Add.number, F.text)
        click(self.admins, F.data == "adm")
        click(self.add_admin, F.data == "adm:add")
        click(self.delete_admin, F.data.startswith("adel:"))
        message(self.chat_shared, F.chat_shared)
        message(self.user_shared, F.users_shared)
        message(self.close, F.text == CANCEL)
        message(self.on_word, Add.word, F.text)
        message(self.on_resolver, Add.resolver, F.text)

    # Fetch old posts
    async def _ask_count(self, q: CallbackQuery, source: int) -> None:
        numbers = [(str(n), f"fn:{source}:{n}") for n in (5, 10, 20, 50)]
        await show(q, "<b>⏮ Fetch old posts</b>\nHow many of the latest posts?",
                   kb(numbers, [("✏️ Custom number", f"fcustom:{source}")], BACK))

    async def fetch_menu(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await state.clear()
        sources = self.store.channels("source")
        if len(sources) == 1:
            await self._ask_count(q, sources[0][0])
            return
        rows = [[(title[:40], f"fsrc:{chat}")] for chat, title in sources]
        if len(sources) > 1:
            rows.insert(0, [("📚 All channels", "fsrc:0")])  # 0 = every source
        await show(q, "Choose a source channel." if rows else "Add a source channel first.",
                   kb(*rows, [("📡 Channels", "ch")], BACK))

    async def fetch_source(self, q: CallbackQuery) -> None:
        await q.answer()
        await self._ask_count(q, int(q.data.split(":")[1]))

    async def fetch_custom(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await state.set_state(Add.count)
        await state.update_data(source=int(q.data.split(":")[1]))
        await show(q, "Send a number from 1 to 100.", kb([(CANCEL, "menu")]))

    async def fetch_run(self, q: CallbackQuery) -> None:
        _, source, count = q.data.split(":")
        await q.answer("Fetching...")
        await self._fetch(q.message, int(source), int(count))

    async def on_count(self, msg: Message, state: FSMContext) -> None:
        text = msg.text.strip()
        if not (text.isdecimal() and 1 <= int(text) <= 100):
            await msg.answer("Send a number from 1 to 100.", reply_markup=kb([(CANCEL, "menu")]))
            return
        source = (await state.get_data())["source"]
        await state.clear()
        await self._fetch(msg, source, int(text))

    async def _fetch(self, msg: Message, source: int, count: int) -> None:
        if not (self.worker.client and self.worker.client.is_connected()):
            await msg.answer("Connect the user account first.", reply_markup=kb([("👤 Account", "acc")], BACK))
            return
        chosen = [c for c in self.store.channels("source") if source in (0, c[0])]
        if not chosen:
            await msg.answer("That source channel was removed.", reply_markup=kb(BACK))
            return
        await msg.answer(f"⏳ Reading the last {count} posts from {len(chosen)} channel(s)...")
        added, published, seen, failed = 0, [], 0, []
        for chat, title in chosen:
            try:
                new, old, waiting = await self.worker.fetch_last(chat, count)
            except Exception as e:  # one bad channel must not stop the others
                failed.append(f"⚠️ {title[:30]}: {type(e).__name__}")
                continue
            added, seen, published = added + new, seen + waiting, published + old
        published = list(dict.fromkeys(published))
        if failed:
            await msg.answer("\n".join(failed))
        self.seen[msg.chat.id] = (source, count, published)
        again = [(f"♻️ Post again ({len(published)})", "again:ask")] if published else []
        await msg.answer(f"✅ Queued: {added}\n📤 Already published: {len(published)}\n↩️ Already waiting: {seen}",
                         reply_markup=kb(again, [("📥 Queue", "q:0")], BACK))

    async def again(self, q: CallbackQuery) -> None:
        """Queue already published posts again, after a confirmation."""
        data = self.seen.get(q.from_user.id)
        if not data or not data[2]:
            await q.answer("Expired. Fetch again")
            return
        source, count, ids = data
        await q.answer()
        if q.data == "again:ask":
            jobs = [j for j in map(self.store.get, ids) if j]
            names = ", ".join(str(j.number or j.post_number) for j in jobs[:30])
            await show(q, f"<b>Queue {len(jobs)} published post(s) again?</b>\nPost: {names}\n\n"
                          "Each one still waits for your approval.",
                       kb([("✖️ No", "menu")], [("✅ Yes, queue them", "again:yes")]))
            return
        del self.seen[q.from_user.id]
        self.store.clear_history(ids)
        await self._fetch(q.message, source, count)

    # Channels
    async def channels(self, q: CallbackQuery) -> None:
        await q.answer()
        rows = [[(f"{label} ({len(self.store.channels(r))})", f"role:{r}")] for r, label in ROLES.items()]
        await show(q, "<b>📡 Channels</b>\nChoose a group.", kb(*rows, BACK))

    async def _role(self, q: CallbackQuery, role: str) -> None:
        rows = [[(f"❌ {title[:40]}", f"del:{role}:{chat}")] for chat, title in self.store.channels(role)]
        await show(q, f"<b>{ROLES[role]} channels</b>\nTap ❌ to remove.",
                   kb(*rows, [("➕ Add channel", f"add:{role}")], [("◀️ Back", "ch")] + BACK))

    async def role(self, q: CallbackQuery) -> None:
        await q.answer()
        await self._role(q, q.data.split(":")[1])

    async def remove(self, q: CallbackQuery) -> None:
        _, role, chat = q.data.split(":")
        self.store.remove_channel(role, int(chat))
        await q.answer("Removed")
        await self._role(q, role)

    async def add(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await state.clear()
        role = q.data.split(":")[1]
        request = KeyboardButtonRequestChat(
            request_id=list(ROLES).index(role) + 1, chat_is_channel=True, request_title=True)
        await q.message.answer(f"Select a {role} channel", reply_markup=picker(
            KeyboardButton(text="📋 Select channel", request_chat=request)))

    async def chat_shared(self, msg: Message) -> None:
        shared = msg.chat_shared
        role, chat = list(ROLES)[shared.request_id - 1], shared.chat_id
        others = [r for r in ROLES if (r == "source") != (role == "source")]
        if any(chat == c for r in others for c, _ in self.store.channels(r)):
            await msg.answer("⛔ A channel cannot be both source and destination (it would loop).",
                             reply_markup=ReplyKeyboardRemove())
            return
        self.store.add_channel(role, chat, shared.title or str(chat))
        note = ""
        try:
            if role == "main":
                member = await self.control.bot.get_chat_member(chat, self.control.bot.id)
                if member.status != "administrator":
                    note = "\n⚠️ Make the bot an admin of this channel."
            elif self.worker.client:
                await self.worker.client.get_dialogs()
                await self.worker.client.get_entity(chat)
        except Exception:
            note = ("\n⚠️ Make the bot an admin of this channel." if role == "main"
                    else "\n⚠️ The user account cannot see this channel. Join it first.")
        await msg.answer(f"✅ Channel added{note}", reply_markup=ReplyKeyboardRemove())
        if role == "source":
            await msg.answer(
                "New posts from it will be taken automatically.\nAlso take its old posts?",
                reply_markup=kb([(f"Last {n}", f"fn:{chat}:{n}") for n in (5, 10, 20)],
                                [("✏️ Custom number", f"fcustom:{chat}")],
                                [("🆕 Only new posts", "ch")], BACK))
            return
        await msg.answer("Continue:", reply_markup=kb([("📡 Channels", "ch")], BACK))

    # Settings
    async def _settings(self, q: CallbackQuery) -> None:
        approval = self.store.setting("approval", int(self.cfg.approval))
        as_file = self.store.setting("photos_as_file", int(self.cfg.photos_as_file))
        count = self.store.setting("photo_count", self.cfg.photo_count)
        targets = len(self.store.resolvers(self.cfg.resolver_bot))
        await show(q, "<b>⚙️ Settings</b>", kb(
            [(f"Approval: {'✅ On' if approval else '⬜ Off'}", f"tog:approval:{1 - approval}")],
            [(f"Photos: {'📄 Original' if as_file else '🖼 Compressed'}", f"tog:photos_as_file:{1 - as_file}")],
            [(f"🖼 Photos per post: {count}", f"cnt:{count}")],
            [("➖ Less", f"cnt:{max(count - 1, 0)}"), ("➕ More", f"cnt:{min(count + 1, 10)}")],
            [(f"🤖 Bypass targets: {targets}", "res")],
            [(f"🔢 Next post number: {self.store.last_number() + 1}", "num:set")],
            [("🧹 Footer words", "words"), ("👥 Admins", "adm")], BACK))

    async def settings(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await state.clear()
        await self._settings(q)

    async def toggle(self, q: CallbackQuery) -> None:
        _, name, value = q.data.split(":")
        self.store.set_setting(name, int(value))
        await q.answer("Saved")
        await self._settings(q)

    async def count(self, q: CallbackQuery) -> None:
        self.store.set_setting("photo_count", int(q.data.split(":")[1]))
        await q.answer()
        await self._settings(q)

    async def ask_text(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        target, prompt, back = {
            "word:add": (Add.word, "Send the word or phrase. Caption lines containing it are removed.", "set"),
            "res:set": (Add.resolver, "Send @bot, @group or a chat ID. If it needs a command, "
                                      "add it after a space: @group /bypass", "res"),
            "num:set": (Add.number, "Send the number for the next published post.", "set"),
        }[q.data]
        await state.set_state(target)
        await show(q, prompt, kb([(CANCEL, back)]))

    async def on_word(self, msg: Message, state: FSMContext) -> None:
        words = json.loads(self.store.get_text("footer", "[]"))
        self.store.set_setting("footer", json.dumps(words + [msg.text.strip()[:60]]))
        await state.clear()
        await msg.answer("✅ Added", reply_markup=kb([("🧹 Footer words", "words")], BACK))

    async def on_resolver(self, msg: Message, state: FSMContext) -> None:
        entry, items = msg.text.strip(), self.store.resolvers(self.cfg.resolver_bot)
        self.store.set_setting("resolvers", json.dumps(items + [entry] * (entry not in items)))
        await state.clear()
        await msg.answer("✅ Added. The user account must have started the bot or joined the chat.",
                         reply_markup=kb([("🤖 Bypass targets", "res")], BACK))

    async def on_number(self, msg: Message, state: FSMContext) -> None:
        text = msg.text.strip()
        if not (text.isdecimal() and int(text) >= 1):
            await msg.answer("Send a number, 1 or higher.", reply_markup=kb([(CANCEL, "set")]))
            return
        self.store.set_setting("last_number", int(text) - 1)
        await state.clear()
        await msg.answer(f"✅ Next post will be {int(text)}", reply_markup=kb([("⚙️ Settings", "set")], BACK))

    async def _resolvers(self, q: CallbackQuery) -> None:
        items = self.store.resolvers(self.cfg.resolver_bot)
        rows = [[(f"❌ {item[:40]}", f"rdel:{i}")] for i, item in enumerate(items)]
        await show(q, "<b>🤖 Bypass targets</b>\nTried from top to bottom.",
                   kb(*rows, [("➕ Add", "res:set")], [("◀️ Back", "set")] + BACK))

    async def resolvers(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await state.clear()
        await self._resolvers(q)

    async def delete_resolver(self, q: CallbackQuery) -> None:
        items, index = self.store.resolvers(self.cfg.resolver_bot), int(q.data.split(":")[1])
        if index < len(items):
            items.pop(index)
            self.store.set_setting("resolvers", json.dumps(items))
        await q.answer("Removed")
        await self._resolvers(q)

    async def _words(self, q: CallbackQuery) -> None:
        words = json.loads(self.store.get_text("footer", "[]"))
        rows = [[(f"❌ {w[:40]}", f"wdel:{i}")] for i, w in enumerate(words)]
        await show(q, "<b>🧹 Footer words</b>\nDefaults from .env also apply.",
                   kb(*rows, [("➕ Add", "word:add")], [("◀️ Back", "set")] + BACK))

    async def words(self, q: CallbackQuery) -> None:
        await q.answer()
        await self._words(q)

    async def delete_word(self, q: CallbackQuery) -> None:
        words = json.loads(self.store.get_text("footer", "[]"))
        index = int(q.data.split(":")[1])
        if index < len(words):
            words.pop(index)
            self.store.set_setting("footer", json.dumps(words))
        await q.answer("Removed")
        await self._words(q)

    # Admins (only owners listed in ADMIN_ID may change them)
    async def _admins(self, q: CallbackQuery) -> None:
        rows = [[(f"❌ {a}", f"adel:{a}")] for a in json.loads(self.store.get_text("admins", "[]"))]
        owners = ", ".join(str(a) for a in self.cfg.admin_ids)
        await show(q, f"<b>👥 Admins</b>\nOwners: <code>{owners}</code>",
                   kb(*rows, [("➕ Add admin", "adm:add")], [("◀️ Back", "set")] + BACK))

    async def admins(self, q: CallbackQuery) -> None:
        if q.from_user.id not in self.cfg.admin_ids:
            await q.answer("Owners only", show_alert=True)
            return
        await q.answer()
        await self._admins(q)

    async def add_admin(self, q: CallbackQuery) -> None:
        if q.from_user.id not in self.cfg.admin_ids:
            await q.answer("Owners only", show_alert=True)
            return
        await q.answer()
        request = KeyboardButtonRequestUsers(request_id=9, max_quantity=1, user_is_bot=False)
        await q.message.answer("Select the new admin. They must send /start to the bot.",
                               reply_markup=picker(KeyboardButton(text="👤 Select user", request_users=request)))

    async def user_shared(self, msg: Message) -> None:
        if msg.from_user.id not in self.cfg.admin_ids:
            return
        admins = json.loads(self.store.get_text("admins", "[]"))
        new = msg.users_shared.users[0].user_id
        self.store.set_setting("admins", json.dumps(sorted(set(admins) | {new})))
        await msg.answer("✅ Admin added", reply_markup=ReplyKeyboardRemove())

    async def delete_admin(self, q: CallbackQuery) -> None:
        if q.from_user.id not in self.cfg.admin_ids:
            await q.answer("Owners only", show_alert=True)
            return
        admins = json.loads(self.store.get_text("admins", "[]"))
        self.store.set_setting("admins", json.dumps([a for a in admins if a != int(q.data[5:])]))
        await q.answer("Removed")
        await self._admins(q)

    async def close(self, msg: Message) -> None:
        await msg.answer("Cancelled", reply_markup=ReplyKeyboardRemove())
