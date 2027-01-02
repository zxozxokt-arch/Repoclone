"""Telethon user session: ingest source posts and publish media."""
import asyncio
import hashlib
import html
import io
import json
import logging
import re
import shutil
import time
from contextlib import suppress
from itertools import groupby
from pathlib import Path

from aiogram.exceptions import TelegramRetryAfter
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeVideo

from bot_control import BotControl
from config import Settings
from live import Live
from media_probe import ensure_streamable
from media_probe import run as run_command
from models import OWNER, Job, NeedsInput
from router import QuotaError, classify, download_images, fetch_preview, is_mega, mega_download, message_urls, resolve_via_bot
from sanitizer import clean_text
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
        self.progress = ""  # shown on the Control screen
        self.bypass_lock = asyncio.Lock()  # replies must not get mixed up
        self.live = Live(control)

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
        client.add_event_handler(self._on_message, events.NewMessage())
        client.add_event_handler(self._on_album, events.Album())
        self.client = client

    async def stop(self) -> None:
        """Disconnect the user client, if any."""
        if self.client:
            await self.client.disconnect()
            self.client = None

    async def _on_message(self, event: events.NewMessage.Event) -> None:
        """Handle a single post."""
        if not event.message.grouped_id:
            self._route([event.message])

    async def _on_album(self, event: events.Album.Event) -> None:
        """Handle an album post."""
        self._route(list(event.messages))

    def _route(self, messages: list) -> None:
        """Queue a copy for every admin who follows this source."""
        admins = self.control.admins()
        for owner in self.store.source_owners(messages[0].chat_id):
            if owner in admins:
                OWNER.set(owner)
                self._ingest(messages)

    def _ingest(self, messages: list) -> bool:
        """Queue a source post. Only its links are used."""
        source = messages[0].chat_id
        preview, dest = classify(message_urls(messages), self.cfg.preview_hosts)
        if not (preview or dest):
            return False
        job = Job(source, [m.id for m in messages], "", preview, dest, bool(dest and is_mega(dest)))
        if not self.store.add(dest or preview, job):
            log.info("Duplicate post ignored")
            return False
        return True

    async def fetch_last(self, source: int, count: int) -> tuple[int, list[int], int]:
        """Queue the newest `count` posts that have a link, oldest first. Returns (added, seen)."""
        await self.client.get_dialogs()
        messages = [m async for m in self.client.iter_messages(source, limit=count * 15) if not m.action]
        groups = (sorted(g, key=lambda m: m.id)
                  for _, g in groupby(messages, key=lambda m: m.grouped_id or m.id))
        posts = [p for p in groups
                 if any(classify(message_urls(p), self.cfg.preview_hosts))][:count]
        added, published = 0, []
        for post in reversed(posts):
            if self._ingest(post):
                added += 1
                continue
            preview, dest = classify(message_urls(post), self.cfg.preview_hosts)
            old = self.store.find(dest or preview)
            if old and old.status == "published":
                published.append(old.post_number)
        return added, published, len(posts) - added - len(published)

    async def run(self) -> None:
        """Process one job at a time with bounded retries."""
        while True:
            OWNER.set(None)
            ready = (self.client and self.client.is_connected()
                     and time.time() >= self.store.setting("quota_until", 0))
            job = self.store.next_due() if ready else None
            if not job:
                await asyncio.sleep(3)
                continue
            OWNER.set(job.owner)  # settings, numbering and alerts belong to this admin
            if job.owner not in self.control.admins():
                job.status = "skipped"
                self.store.save(job)
                continue
            try:
                work = self._publish(job) if job.status == "approved" else self._prepare(job)
                if not await self.live.run(job, work):
                    if not self.live.stopping:  # Stop keeps the post queued, Cancel drops it
                        job.status, job.error = "skipped", "cancelled by admin"
                        job.discard_files(self.cfg.data_dir)
                    with suppress(Exception):
                        await run_command("mega-transfers", "-c", "-a", timeout=30)
            except FloodWaitError as e:
                job.next_try = time.time() + e.seconds + 5
            except TelegramRetryAfter as e:
                job.next_try = time.time() + e.retry_after + 5
            except QuotaError:
                self.store.set_setting("quota_until", int(time.time()) + 3600)
                await self.control.notify("⏳ Mega transfer quota reached. Waiting 1 hour.")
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
                    job.discard_files(self.cfg.data_dir)
                    await self.control.notify(f"Post {job.post_number} failed: {job.error}")
            self.progress = ""
            self.store.save(job)
            await self.live.finish(job)

    async def bypass(self, url: str) -> str | None:
        """Try each bypass target in turn until one returns a Mega link."""
        entries, errors = self.store.resolvers(self.cfg.resolver_bot), 0
        async with self.bypass_lock:
            for entry in entries:
                try:
                    found = await resolve_via_bot(self.client, entry, url, self.cfg.resolver_timeout)
                    if found:
                        return found
                except FloodWaitError:
                    raise
                except Exception as e:
                    errors += 1
                    log.warning("Bypass target %s failed: %s", entry, e)
        if entries and errors == len(entries):
            raise RuntimeError("no bypass target is reachable")
        return None

    async def _prepare(self, job: Job) -> None:
        """Collect links and photos, then ask for approval."""
        folder = self.cfg.data_dir / str(job.post_number)
        folder.mkdir(parents=True, exist_ok=True)
        if "preview" not in job.done:  # caption and photos come from the preview page only
            if not job.preview_url:
                raise NeedsInput("this post has no preview link. Tap Skip")
            mega, images, caption = await fetch_preview(job.preview_url)
            if not (caption or images):
                raise NeedsInput("the preview page gave no text or photos")
            words = json.loads(self.store.get_text("footer", "[]"))
            job.text = clean_text(caption, self.cfg.footer_patterns + [re.escape(x) for x in words])
            job.photos = await download_images(images, folder)
            job.selected = []
            if mega and not job.resolved_url:
                job.resolved_url, job.is_mega_link = mega, True
            job.done.append("preview")
            self.live.current.done("✅ Preview read")
        resolvers = self.store.resolvers(self.cfg.resolver_bot)
        if job.resolved_url and not job.is_mega_link and resolvers:
            self.live.current.stage = "🔓 Bypassing link..."
            found = await self.bypass(job.resolved_url)
            if not found:
                job.status, job.error = "skipped", "link not bypassed"
                job.discard_files(self.cfg.data_dir)
                return
            job.resolved_url, job.is_mega_link = found, True
            self.live.current.done("✅ Bypass")
        if job.resolved_url and self.store.url_seen(job.resolved_url, job.post_number):
            job.status = "skipped"
            job.discard_files(self.cfg.data_dir)
            await self.control.notify(f"Post {job.post_number} skipped: duplicate link")
            return
        if not job.resolved_url:
            raise NeedsInput(f"no link. Open the post and tap Set link")
        if not job.selected:
            job.selected = list(range(1, min(self.store.setting("photo_count", self.cfg.photo_count), len(job.photos)) + 1))
        if (job.repeat_of or self.store.setting("approval", int(self.cfg.approval))) and not job.approved:
            await self.control.send_card(job)
            job.status = "awaiting_approval"
        else:
            job.approved, job.status = True, "approved"

    def _progress(self, label: str):
        """Upload callback that records the percentage."""
        def update(current: int, size: int) -> None:
            self.progress = f"{label}: {current * 100 // max(size, 1)}%"
            if self.live.current:
                self.live.current.sent = self.live.current.base + current
        return update

    def _mark(self, job: Job, part: str, number: int) -> None:
        """Record a sent part; the post number is used up once something is sent."""
        job.done.append(part)
        if not job.number:
            job.number = number
            self.store.set_setting("last_number", number)
        self.store.save(job)

    async def _publish(self, job: Job) -> None:
        """Publish to every configured destination."""
        mains = [] if job.route == "mega" else [c for c, _ in self.store.channels("main")]
        megas = [c for c, _ in self.store.channels("mega")] if job.is_mega_link else []
        if (job.route != "mega" and not mains) or (job.is_mega_link and not megas):
            raise NeedsInput("add the destination channel in Channels, then tap Retry")
        folder = self.cfg.data_dir / str(job.post_number)
        folder.mkdir(parents=True, exist_ok=True)
        text = f"{job.text or 'Pending'}\n"
        number = job.number or self.store.last_number() + 1
        if megas:
            await self._publish_mega(job, number, folder, megas)
        for target in mains:
            if f"main:{target}" not in job.done:
                self.live.current.stage = "📢 Posting to Main"
                await self.control.publish_main(job, text, target, number)
                self._mark(job, f"main:{target}", number)
        gap = self.store.setting("gap", 0)
        self.store.set_setting("next_slot", int(time.time()) + gap * 60)
        job.status, job.error = "published", None
        shutil.rmtree(folder, ignore_errors=True)

    async def _publish_mega(self, job: Job, number: int, folder: Path, targets: list[int]) -> None:
        """Upload photos and numbered videos to the Mega channels (no text document)."""
        self.progress = f"Queue #{job.post_number}: downloading"
        mode = self.store.get_text("mega_mode", "auto")
        live = self.live.current
        live.folder = folder / "mega"
        files = await mega_download(job.resolved_url, folder / "mega", mode)
        live.folder = None
        live.done(f"✅ Download: {sum(f.stat().st_size for f in files) / 1e6:.0f} MB")
        live.stage = "🔍 Checking files"
        if not files:
            raise NeedsInput("no video files in the Mega link")
        unique: dict[str, Path] = {}
        for f in files:
            digest = await asyncio.to_thread(sha256, f)
            if self.store.hash_owner(digest) in (None, job.post_number):
                unique.setdefault(digest, f)
        if not unique:
            raise NeedsInput("all videos were already published")
        total, ready = len(unique), []
        self.progress = f"Queue #{job.post_number}: converting"
        for index, (digest, f) in enumerate(unique.items(), 1):  # convert before sending anything
            if not all(f"video:{digest}:{t}" in job.done for t in targets):
                live.stage = f"🎬 Convert: {index}/{total}"
                ready.append((index, digest, *await ensure_streamable(f)))
        live.done(f"✅ Convert: {len(ready)} file(s)")
        live.upload_started(sum(path.stat().st_size for _, digest, path, *_ in ready
                                for t in targets if f"video:{digest}:{t}" not in job.done))

        head = f"<b>Post {number}</b>"
        full = f"{head}\n{html.escape(job.text[:900])}\n\nTotal files: {total}"
        photos = job.selected_photos()
        as_file = bool(self.store.setting("photos_as_file", int(self.cfg.photos_as_file)))
        for target in targets:
            if photos and f"photos:{target}" not in job.done:  # first item carries the caption
                await self.client.send_file(target, photos, caption=full, parse_mode="html",
                                            force_document=as_file)
                self._mark(job, f"photos:{target}", number)
            for index, digest, path, info, thumb in ready:
                if f"video:{digest}:{target}" in job.done:
                    continue
                count = f"File number :- {index}/{total}"
                caption = f"{full}\n{count}" if index == 1 and not photos else f"{head}\n{count}"
                live.stage = f"⬆️ Upload: {index}/{total}"
                await self.client.send_file(
                    target, str(path), progress_callback=self._progress(f"Uploading {index}/{total}"), caption=caption, parse_mode="html", thumb=str(thumb),
                    force_document=False, supports_streaming=True,
                    attributes=[DocumentAttributeVideo(
                        duration=round(info.duration), w=info.width, h=info.height,
                        supports_streaming=True)])
                live.base += path.stat().st_size
                live.sent = live.base
                self.store.add_hash(digest, job.post_number)
                self._mark(job, f"video:{digest}:{target}", number)
