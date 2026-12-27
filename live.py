"""One self-updating progress message per post."""
import asyncio
import time
from contextlib import suppress
from pathlib import Path

from aiogram import F
from aiogram.types import CallbackQuery

from bot_control import STATUS, BotControl, kb
from models import Job

INTERVAL = 5  # seconds between edits


def folder_size(path: Path) -> int:
    total = 0
    for f in path.rglob("*"):
        with suppress(OSError):  # files are renamed while downloading
            total += f.stat().st_size if f.is_file() else 0
    return total


class Progress:
    """State of the running job, rendered as text."""

    def __init__(self, job: Job) -> None:
        self.job, self.owner = job.post_number, job.owner
        self.lines: list[str] = []          # finished steps
        self.stage = "⚙️ Starting"
        self.folder: Path | None = None     # set while downloading
        self.seen = (time.time(), 0)
        self.size = self.sent = self.base = 0
        self.started = 0.0

    def done(self, line: str) -> None:
        self.lines.append(line)
        self.stage = ""

    def upload_started(self, size: int) -> None:
        self.size, self.started = size, time.time()

    def render(self) -> str:
        out = [f"📦 Queue #{self.job}", *self.lines]
        if self.folder:
            now, size = time.time(), folder_size(self.folder)
            speed = max(size - self.seen[1], 0) / max(now - self.seen[0], 1)
            self.seen = (now, size)
            out.append(f"⬇️ Download: {size / 1e6:.0f} MB · {speed / 1e6:.1f} MB/s")
        elif self.stage:
            out.append(self.stage)
        if self.size and 0 < self.sent < self.size:
            percent = min(self.sent * 100 // self.size, 100)
            left = (time.time() - self.started) * max(self.size - self.sent, 0) / self.sent
            out.append(f"{'▓' * (percent // 10)}{'░' * (10 - percent // 10)} {percent}%")
            out.append(f"⏱ about {int(left // 60) + 1} min left")
        return "\n".join(out)


class Live:
    def __init__(self, control: BotControl) -> None:
        self.control, self.store = control, control.store
        self.messages: dict[int, int] = {}  # job -> message ID
        self.current: Progress | None = None
        self.task: asyncio.Task | None = None
        self.stopping = False  # True: stop but keep the post queued
        control.dp.callback_query.register(self.button, F.data.startswith("live:"))

    async def _write(self, job: int, owner: int, text: str, markup=None) -> None:
        with suppress(Exception):  # progress must never break a job
            if job in self.messages:
                await self.control.bot.edit_message_text(
                    text=text, chat_id=owner, message_id=self.messages[job], reply_markup=markup)
            else:
                sent = await self.control.bot.send_message(owner, text, reply_markup=markup)
                self.messages[job] = sent.message_id

    async def _updates(self, p: Progress) -> None:
        while True:
            pause = "▶️ Resume queue" if self.store.setting("paused", 0) else "⏸ Pause queue"
            await self._write(p.job, p.owner, p.render(), kb(
                [(pause, f"live:pause:{p.job}"), ("✖️ Cancel post", f"live:cancel:{p.job}")]))
            await asyncio.sleep(INTERVAL)

    async def run(self, job: Job, work) -> bool:
        """Run a job coroutine while showing progress; False means the admin cancelled it."""
        self.current, self.stopping = Progress(job), False
        self.task = asyncio.create_task(work)
        updates = asyncio.create_task(self._updates(self.current))
        try:
            await asyncio.wait({self.task})
        finally:
            updates.cancel()
            if not self.task.done():  # shutting down
                self.task.cancel()
            with suppress(asyncio.CancelledError):
                await updates
        if self.task.cancelled():
            return False
        self.task.result()
        return True

    async def finish(self, job: Job) -> None:
        """Write the outcome into the same message."""
        p, self.current, self.task = self.current, None, None
        waiting = job.status in ("new", "approved")
        title = STATUS[job.status]
        if self.stopping and waiting:
            title = "⏹ Stopped. Tap Resume in Control to continue"
        elif job.status == "published":
            title = f"✅ Published as Post {job.number}"
        elif waiting and self.store.setting("quota_until", 0) > time.time():
            title = "⏳ Waiting for Mega quota"
        elif waiting and job.next_try > time.time():
            title = "🔁 Will retry"
        elif waiting:
            title = "⏳ Ready to publish"
        lines = [f"📦 Queue #{job.post_number}", *(p.lines if p else []), title]
        if job.error:
            lines.append(f"⚠️ {job.error}")
        final = job.status in ("published", "skipped", "failed", "pending")
        markup = kb([("📄 Open post", f"j:{job.post_number}"), ("🏠 Menu", "menu")]) if final else None
        await self._write(job.post_number, job.owner, "\n".join(lines), markup)
        if final:
            self.messages.pop(job.post_number, None)

    def stop(self, owner: int) -> bool:
        """Stop this admin's running post without removing it from the queue."""
        if not (self.current and self.task and self.current.owner == owner):
            return False
        self.stopping = True
        self.task.cancel()
        return True

    async def button(self, q: CallbackQuery) -> None:
        _, verb, number = q.data.split(":")
        if verb == "pause":
            paused = 1 - self.store.setting("paused", 0)
            self.store.set_setting("paused", paused)
            await q.answer("Paused after this post" if paused else "Resumed")
            return
        p = self.current
        if not (p and self.task and p.job == int(number) and p.owner == q.from_user.id):
            await q.answer("This post is not running")
            return
        self.task.cancel()
        await q.answer("Cancelling...")
