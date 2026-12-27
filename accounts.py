"""Dashboard plus button-driven login for the Telegram user session and Mega."""
import logging

from aiogram import F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from telethon import TelegramClient
from telethon.errors import (PasswordHashInvalidError, PhoneCodeInvalidError,
                             SessionPasswordNeededError)
from telethon.sessions import StringSession

from bot_control import EDITABLE, BotControl, kb, show
from media_probe import run
from user_worker import UserWorker

log = logging.getLogger(__name__)
CANCEL = kb([("✖️ Cancel", "menu")])
HOME = kb([("🏠 Menu", "menu")])
MODES = {"auto": "Auto", "account": "With account", "anonymous": "Without account"}


class Login(StatesGroup):
    phone = State()
    code = State()
    password = State()


class Mega(StatesGroup):
    otp = State()
    email = State()
    password = State()


def keypad() -> InlineKeyboardMarkup:
    """Numeric pad, so the login code is never sent as a chat message."""
    rows = [[(str(d), f"k:{d}") for d in range(i, i + 3)] for i in (1, 4, 7)]
    return kb(*rows, [("⌫", "k:del"), ("0", "k:0"), ("✅ OK", "k:ok")], [("✖️ Cancel", "menu")])


def code_text(code: str, note: str = "") -> str:
    return f"{note}<b>🔢 Enter the login code</b>\n\n<code>{' '.join(code) or '_ _ _ _ _'}</code>"


async def wipe(msg: Message) -> None:
    """Delete a message that holds a secret."""
    try:
        await msg.delete()
    except Exception:
        await msg.answer("Please delete your last message yourself.")


class Accounts:
    def __init__(self, control: BotControl, worker: UserWorker) -> None:
        """Register the screens."""
        self.cfg, self.store, self.worker = control.cfg, control.store, worker
        self.pending: TelegramClient | None = None
        self.phone = self.code_hash = ""
        on_click, on_message = control.dp.callback_query.register, control.dp.message.register
        on_message(self.start, Command("start"))
        on_click(self.menu, F.data == "menu")
        on_click(self.account, F.data == "acc")
        on_click(self.login, F.data == "acc:login")
        on_click(self.confirm, F.data.in_({"acc:out", "mega:out"}))
        on_click(self.logout, F.data.in_({"acc:yes", "mega:yes"}))
        on_click(self.mega, F.data == "mega")
        on_click(self.mega_mode, F.data == "mega:mode")
        on_click(self.mega_login, F.data.in_({"mega:login", "mega:2fa"}))
        on_click(self.key, Login.code, F.data.startswith("k:"))
        on_message(self.on_phone, Login.phone, F.text)
        on_message(self.on_password, Login.password, F.text)
        on_message(self.on_otp, Mega.otp, F.text)
        on_message(self.on_email, Mega.email, F.text)
        on_message(self.on_mega_password, Mega.password, F.text)

    async def _reset(self, state: FSMContext) -> None:
        """Leave the current flow and drop any half-finished login."""
        if self.pending:
            await self.pending.disconnect()
            self.pending = None
        await state.clear()

    def _connected(self) -> bool:
        return bool(self.worker.client and self.worker.client.is_connected())

    async def _mega_info(self) -> str | None:
        try:
            return (await run("mega-whoami", timeout=60)).decode().strip()
        except Exception:
            return None

    async def _dashboard(self) -> tuple[str, InlineKeyboardMarkup]:
        counts = self.store.counts()
        waiting = sum(counts.get(s, 0) for s in EDITABLE)
        working = counts.get("new", 0) + counts.get("approved", 0)
        user = "🟢 Connected" if self._connected() else "🔴 Not connected"
        mega = "🟢 Connected" if await self._mega_info() else "🔴 Not connected"
        text = (f"<b>📡 Publisher Dashboard</b>\n\n👤 User account: {user}\n☁️ Mega: {mega}\n\n"
                f"📥 Needs action: <b>{waiting}</b>\n⚙️ Processing: <b>{working}</b>\n"
                f"✅ Published: <b>{counts.get('published', 0)}</b>")
        return text, kb([(f"📥 Queue ({waiting})", "q:0"), ("🔄 Refresh", "menu")],
                        [("👤 Account", "acc"), ("☁️ Mega", "mega")], [("📡 Channels", "ch"), ("⚙️ Settings", "set")], [("⏮ Fetch old posts", "fetch"), ("🛠 Control", "ops")],
                        [("🩺 System check", "diag"), ("🧪 Test link", "test")])

    async def start(self, msg: Message, state: FSMContext) -> None:
        await self._reset(state)
        text, markup = await self._dashboard()
        await msg.answer(text, reply_markup=markup, parse_mode="HTML")

    async def menu(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await self._reset(state)
        await show(q, *await self._dashboard())

    async def account(self, q: CallbackQuery) -> None:
        await q.answer()
        button = ("🚪 Log out", "acc:out") if self._connected() else ("🔑 Log in", "acc:login")
        status = "🟢 Connected" if self._connected() else "🔴 Not connected"
        await show(q, f"<b>👤 User account</b>\n\n{status}", kb([button], [("🏠 Menu", "menu")]))

    async def confirm(self, q: CallbackQuery) -> None:
        await q.answer()
        kind = q.data.split(":")[0]
        await show(q, "Are you sure you want to log out?",
                   kb([("✅ Yes", f"{kind}:yes"), ("✖️ No", "menu")]))

    async def logout(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await self._reset(state)
        try:
            if q.data.startswith("mega"):
                await run("mega-logout", timeout=60)
            else:
                if self.worker.client:
                    await self.worker.client.log_out()
                    self.worker.client = None
                self.worker.session_file.unlink(missing_ok=True)
        except Exception as e:
            await show(q, f"Logout failed: {type(e).__name__}", HOME)
            return
        await show(q, "✅ Logged out", HOME)

    async def login(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await self._reset(state)
        await state.set_state(Login.phone)
        await show(q, "📱 Send the phone number of your account, like +91XXXXXXXXXX", CANCEL)

    async def on_phone(self, msg: Message, state: FSMContext) -> None:
        self.phone = msg.text.strip()
        await wipe(msg)
        try:
            self.pending = TelegramClient(StringSession(), self.cfg.api_id, self.cfg.api_hash)
            await self.pending.connect()
            self.code_hash = (await self.pending.send_code_request(self.phone)).phone_code_hash
        except Exception as e:
            await self._reset(state)
            await msg.answer(f"Login failed: {type(e).__name__}", reply_markup=HOME)
            return
        await state.set_state(Login.code)
        await msg.answer(code_text(""), reply_markup=keypad(), parse_mode="HTML")

    async def key(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        key, code = q.data[2:], (await state.get_data()).get("code", "")
        if key != "ok":
            code = code[:-1] if key == "del" else (code + key)[:8]
            await state.update_data(code=code)
            await show(q, code_text(code), keypad())
            return
        if not code:
            return
        try:
            await self.pending.sign_in(self.phone, code, phone_code_hash=self.code_hash)
        except SessionPasswordNeededError:
            await state.set_state(Login.password)
            await show(q, "🔐 Send your two-step verification password", CANCEL)
        except PhoneCodeInvalidError:
            await state.update_data(code="")
            await show(q, code_text("", "❌ Wrong code\n\n"), keypad())
        except Exception as e:
            await self._reset(state)
            await show(q, f"Login failed: {type(e).__name__}", HOME)
        else:
            await self._finish(q.message, state)

    async def on_password(self, msg: Message, state: FSMContext) -> None:
        password = msg.text
        await wipe(msg)
        try:
            await self.pending.sign_in(password=password)
        except PasswordHashInvalidError:
            await msg.answer("❌ Wrong password. Send it again.", reply_markup=CANCEL)
        except Exception as e:
            await self._reset(state)
            await msg.answer(f"Login failed: {type(e).__name__}", reply_markup=HOME)
        else:
            await self._finish(msg, state)

    async def _finish(self, msg: Message, state: FSMContext) -> None:
        """Store the session with owner-only permissions and start using it."""
        client, self.pending = self.pending, None
        path = self.worker.session_file
        path.touch()
        path.chmod(0o600)
        path.write_text(client.session.save())
        await self.worker.attach(client)
        await state.clear()
        await msg.answer("✅ User account connected", reply_markup=HOME)

    async def mega(self, q: CallbackQuery) -> None:
        await q.answer()
        info = await self._mega_info()
        rows = [[("🚪 Log out", "mega:out")]] if info else [
            [("🔑 Log in", "mega:login"), ("🔐 Log in with 2FA", "mega:2fa")]]
        status = "🟢 Connected" if info else "🔴 Not connected"
        await show(q, f"<b>☁️ Mega account</b>\n\n{status}", kb(*rows, [(f"⬇️ Download: {MODES[self.store.get_text('mega_mode', 'auto')]}", "mega:mode")],
                                  [("🏠 Menu", "menu")]))

    async def mega_mode(self, q: CallbackQuery) -> None:
        """Cycle the download mode (owners only)."""
        modes = list(MODES)
        current = self.store.get_text("mega_mode", "auto")
        self.store.set_setting("mega_mode", modes[(modes.index(current) + 1) % len(modes)])
        await self.mega(q)

    async def mega_login(self, q: CallbackQuery, state: FSMContext) -> None:
        await q.answer()
        await self._reset(state)
        otp = q.data == "mega:2fa"
        await state.set_state(Mega.otp if otp else Mega.email)
        await show(q, "🔢 Send the Mega 2FA code" if otp else "📧 Send the Mega email", CANCEL)

    async def on_otp(self, msg: Message, state: FSMContext) -> None:
        await state.update_data(otp=msg.text.strip())
        await wipe(msg)
        await state.set_state(Mega.email)
        await msg.answer("📧 Send the Mega email", reply_markup=CANCEL)

    async def on_email(self, msg: Message, state: FSMContext) -> None:
        await state.update_data(email=msg.text.strip())
        await wipe(msg)
        await state.set_state(Mega.password)
        await msg.answer("🔑 Send the Mega password", reply_markup=CANCEL)

    async def on_mega_password(self, msg: Message, state: FSMContext) -> None:
        password, data = msg.text, await state.get_data()
        await wipe(msg)
        await state.clear()
        try:
            await run("mega-logout", timeout=60)
        except Exception:
            log.info("No earlier Mega session")
        extra = [f"--auth-code={data['otp']}"] if data.get("otp") else []
        try:
            await run("mega-login", *extra, data["email"], password, timeout=180)
        except Exception as e:
            await msg.answer(f"Mega login failed: {type(e).__name__}", reply_markup=HOME)
            return
        await msg.answer("✅ Mega account connected", reply_markup=HOME)
