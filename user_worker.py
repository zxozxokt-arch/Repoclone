"""Telethon user session: ingest source posts and publish media."""
import asyncio
import hashlib
import io
import logging
import shutil
import time
from pathlib import Path

from aiogram.exceptions import TelegramRetryAfter
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeVideo

from bot_control import BotControl
from config import Settings
from media_probe import ensure_streamable
from models import Job, NeedsInput
from router import classify, download_images, fetch_preview, is_mega, mega_download, message_urls, resolve_via_bot
from sanitizer import clean_text, post_txt
from storage import Storage

log = logging.getLogger(__name__)


def sha256(path: Path) -> str:
    """Hash a file."""
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class UserWorker:
    def __init__(self, cfg: Settings, store: Storage, control: BotControl) -> None:
        """Set up dependencies."""
        self.cfg, self.store, self.control = cfg, store, control
        self.client: TelegramClient | None = None
        self.session_file = cfg.data_dir / "session.txt"

    async def start(self) -> None:
        """Connect with a saved session, or ask the admin to log in."""
        session = (self.session_file.read_text().strip()
                   if self.session_file.exists() else self.cfg.session)
        if session:
            client = TelegramClient(StringSession(session), self.cfg.api_id, self.cfg.api_hash)
            await client.connect()
            if await client.is_user_authorized():
                await self.attach(client)
                return
            await client.disconnect()
        await self.control.notify("User account is not connected. Open the menu and log in")

    async def attach(self, client: TelegramClient) -> None:
        """Replace the current client and subscribe to the source channel."""
        await self.stop()
        await client.get_dialogs()  # fills the entity cache for numeric IDs
        client.add_event_handler(self._on_message, events.NewMessage(chats=self.cfg.source))
        client.add_event_handler(self._on_album, events.Album(chats=self.cfg.source))
        self.client = client

    async def stop(self) -> None:
        """Disconnect the user client, if any."""
        if self.client:
            await self.client.disconnect()
            self.client = None

    async def _on_message(self, event: events.NewMessage.Event) -> None:
        """Handle a single post."""
        if not event.message.grouped_id:
            self._ingest([event.message])

    async def _on_album(self, event: events.Album.Event) -> None:
        """Handle an album post."""
        self._ingest(list(event.messages))

    def _ingest(self, messages: list) -> None:
        """Queue a source post."""
        raw = next((m.raw_text for m in messages if m.raw_text), "")
        preview, dest = classify(message_urls(messages), self.cfg.preview_hosts)
        text = clean_text(raw, self.cfg.footer_patterns)
        job = Job(self.cfg.source, [m.id for m in messages], text, preview, dest,
                  bool(dest and is_mega(dest)))
        key = dest or preview or (hashlib.sha256(text.encode()).hexdigest() if text
                                  else f"{self.cfg.source}:{messages[0].id}")
        if not self.store.add(key, job):
            log.info("Duplicate post ignored")

    async def run(self) -> None:
        """Process one job at a time with bounded retries."""
        while True:
            ready = self.client and self.client.is_connected()
            job = self.store.next_due() if ready else None
            if not job:
                await asyncio.sleep(3)
                continue
            try:
                await (self._publish(job) if job.status == "approved" else self._prepare(job))
            except FloodWaitError as e:
                job.next_try = time.time() + e.seconds + 5
            except TelegramRetryAfter as e:
                job.next_try = time.time() + e.retry_after + 5
            except NeedsInput as e:
                job.status, job.error = "pending", str(e)
                await self.control.notify(f"Post {job.post_number} Pending: {e}")
            except Exception as e:
                log.exception("Post %s failed", job.post_number)
                job.attempts += 1
                job.error = f"{type(e).__name__}: {e}"[:300]
                job.next_try = time.time() + min(3600, 30 * 2 ** job.attempts)
                if job.attempts >= self.cfg.max_attempts:
                    job.status = "failed"
                    await self.control.notify(f"Post {job.post_number} failed: {job.error}")
            self.store.save(job)

    async def _prepare(self, job: Job) -> None:
        """Collect links and photos, then ask for approval."""
        folder = self.cfg.data_dir / str(job.post_number)
        folder.mkdir(parents=True, exist_ok=True)
        if not job.photos:
            for m in await self.client.get_messages(job.source_chat, ids=job.source_msg_ids):
                if m and m.photo:
                    job.photos.append(await m.download_media(file=str(folder / f"photo_{m.id}.jpg")))
        if job.preview_url:
            try:
                mega, images = await fetch_preview(job.preview_url)
                if mega and not job.is_mega_link:
                    job.resolved_url, job.is_mega_link = mega, True
                if not job.photos:
                    job.photos = await download_images(images, folder)
            except Exception as e:
                log.warning("Preview page unavailable: %s", e)
        if job.resolved_url and not job.is_mega_link and self.cfg.resolver_bot:
            found = await resolve_via_bot(self.client, self.cfg.resolver_bot, job.resolved_url,
                                          self.cfg.resolver_timeout)
            if not found:
                raise NeedsInput(f"resolver gave no Mega link. Tap Set link")
            job.resolved_url, job.is_mega_link = found, True
        if job.resolved_url and self.store.url_seen(job.resolved_url, job.post_number):
            job.status = "skipped"
            await self.control.notify(f"Post {job.post_number} skipped: duplicate link")
            return
        if not job.resolved_url:
            raise NeedsInput(f"no link. Open the post and tap Set link")
        if not job.selected:
            job.selected = list(range(1, min(self.cfg.photo_count, len(job.photos)) + 1))
        if self.cfg.approval and not job.approved:
            await self.control.send_card(job)
            job.status = "awaiting_approval"
        else:
            job.approved, job.status = True, "approved"

    def _mark(self, job: Job, part: str) -> None:
        """Record a sent part."""
        job.done.append(part)
        self.store.save(job)

    async def _publish(self, job: Job) -> None:
        """Publish to the target channels."""
        folder = self.cfg.data_dir / str(job.post_number)
        folder.mkdir(parents=True, exist_ok=True)
        text = post_txt(job)
        if job.is_mega_link:
            await self._publish_mega(job, text, folder)
        if job.route != "mega" and "main" not in job.done:
            await self.control.publish_main(job, text)
            self._mark(job, "main")
        job.status, job.error = "published", None
        shutil.rmtree(folder, ignore_errors=True)
        await self.control.notify(f"Post {job.post_number} published")

    async def _publish_mega(self, job: Job, text: str, folder: Path) -> None:
        """Download, convert and upload to the Mega channel."""
        target = self.store.setting("mega", self.cfg.mega)
        files = await mega_download(job.resolved_url, folder / "mega")
        if not files:
            raise NeedsInput("no video files in the Mega link")
        ready = []
        for f in files:  # prepare everything before sending anything
            digest = await asyncio.to_thread(sha256, f)
            if f"video:{digest}" in job.done or self.store.hash_owner(digest) not in (None, job.post_number):
                continue
            ready.append((digest, *await ensure_streamable(f)))
        if not ready and not any(p.startswith("video:") for p in job.done):
            raise NeedsInput("all videos were already published")
        if "txt" not in job.done:
            doc = io.BytesIO(text.encode())
            doc.name = f"post_{job.post_number}.txt"
            await self.client.send_file(target, doc, force_document=True)
            self._mark(job, "txt")
        photos = job.selected_photos()
        if photos and "photos" not in job.done:
            await self.client.send_file(target, photos, force_document=self.cfg.photos_as_file)
            self._mark(job, "photos")
        for digest, path, info, thumb in ready:
            if f"video:{digest}" in job.done:
                continue
            await self.client.send_file(
                target, str(path), caption=f"Post {job.post_number}", thumb=str(thumb),
                force_document=False, supports_streaming=True,
                attributes=[DocumentAttributeVideo(
                    duration=round(info.duration), w=info.width, h=info.height,
                    supports_streaming=True)])
            self.store.add_hash(digest, job.post_number)
            self._mark(job, f"video:{digest}")
