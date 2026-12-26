"""Link extraction, preview page parsing and Mega downloads."""
import logging
import re
import shutil
import asyncio
import time
from html import unescape
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl

from media_probe import run
from sanitizer import URL_RE

log = logging.getLogger(__name__)
PASTE_HOSTS = frozenset({"justpaste.it", "jpst.it"})
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
IMG_RE = re.compile(
    r'(?:<img[^>]+src|property="og:image"[^>]+content)="(https://[^"]+\.(?:jpe?g|png)[^"]*)"', re.I)


def host(url: str) -> str:
    """Hostname without www."""
    return (urlparse(url).hostname or "").removeprefix("www.")


def is_mega(url: str) -> bool:
    """True for Mega links."""
    return host(url) in {"mega.nz", "mega.co.nz"}


def find_urls(text: str) -> list[str]:
    """URLs in plain text."""
    return [u.rstrip(".,;:!?)]}") for u in URL_RE.findall(text)]


def message_urls(messages: list) -> list[str]:
    """URLs in reading order (plain and hidden links), then inline buttons."""
    urls: list[str] = []
    for m in messages:
        for entity, inner in m.get_entities_text():
            if isinstance(entity, MessageEntityTextUrl):
                urls.append(entity.url)
            elif isinstance(entity, MessageEntityUrl):
                urls.append(inner if "://" in inner else f"https://{inner}")
        urls += find_urls(m.raw_text or "")
        urls += [b.url for row in (m.buttons or []) for b in row if b.url]
    return list(dict.fromkeys(urls))


def classify(urls: list[str], preview_hosts: frozenset[str]) -> tuple[str | None, str | None]:
    """Return (preview_url, destination_url); the short link follows the preview link."""
    links = [u for u in urls if host(u) != "t.me"]
    pastes = preview_hosts | PASTE_HOSTS
    index = next((i for i, u in enumerate(links) if host(u) in pastes), None)
    if index is None and len(links) > 1 and not is_mega(links[0]):
        index = 0  # unknown paste domain: the first link is the preview
    preview = None if index is None else links[index]
    others = [u for u in links if u != preview and host(u) not in pastes]
    if mega := next((u for u in others if is_mega(u)), None):
        return preview, mega
    after = [u for u in links[index + 1:] if u in others] if preview else []
    return preview, next(iter(after or others), None)


async def resolve_via_bot(client, bot: str, url: str, timeout: int) -> str | None:
    """Send a link to the resolver bot and wait for a Mega link in its text or buttons."""
    sent = await client.send_message(bot, url)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(3)  # polling also catches edited replies
        replies = [m for m in await client.get_messages(bot, min_id=sent.id, limit=10) if not m.out]
        found = message_urls(replies) + [
            b.url for m in replies for row in (m.buttons or []) for b in row if b.url]
        if mega := next((u for u in found if is_mega(u)), None):
            return mega
    return None


async def fetch_preview(url: str) -> tuple[str | None, list[str]]:
    """Return (mega_link, image_urls) found on an allow-listed preview page."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        async with s.get(url) as r:
            r.raise_for_status()
            page = unescape(await r.text())
    mega = next((u for u in find_urls(page) if is_mega(u)), None)
    return mega, list(dict.fromkeys(IMG_RE.findall(page)))


async def download_images(urls: list[str], folder: Path, limit: int = 10) -> list[str]:
    """Save preview page images to the job folder."""
    paths: list[str] = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        for i, url in enumerate(urls[:limit]):
            try:
                async with s.get(url) as r:
                    r.raise_for_status()
                    if (r.content_length or 0) > 10_000_000:
                        continue
                    path = folder / f"web_{i}{'.png' if '.png' in url.lower() else '.jpg'}"
                    path.write_bytes(await r.read())
                    paths.append(str(path))
            except aiohttp.ClientError as e:
                log.warning("Preview image failed: %s", e)
    return paths


async def mega_download(url: str, dest: Path) -> list[Path]:
    """Download with MEGAcmd (run `mega-login` once beforehand)."""
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    await run("mega-get", url, str(dest))
    return sorted(p for p in dest.rglob("*") if p.suffix.lower() in VIDEO_EXT)
