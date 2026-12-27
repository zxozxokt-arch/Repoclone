"""Link extraction, preview page parsing and Mega downloads."""
import logging
import re
import shutil
import asyncio
import time
from contextlib import suppress
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import aiohttp
from telethon.tl.types import Chat, MessageEntityTextUrl, MessageEntityUrl

from media_probe import run
from models import NeedsInput
from sanitizer import URL_RE

log = logging.getLogger(__name__)
PASTE_HOSTS = frozenset({"justpaste.it", "jpst.it"})
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
AGENT = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}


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


async def resolve_via_bot(client, entry: str, url: str, timeout: int) -> str | None:
    """Send a link to a bot, group or channel ("target [command]") and wait for a Mega link."""
    target, _, command = entry.strip().partition(" ")
    chat = await client.get_entity(int(target) if target.lstrip("-").isdigit() else target)
    group = isinstance(chat, Chat) or getattr(chat, "megagroup", False)
    sent = await client.send_message(chat, f"{command.strip()} {url}".strip())
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(3)  # polling also catches edited replies
        messages = await client.get_messages(chat, min_id=sent.id - 1, limit=100)
        if group:  # only replies to our message, or replies to those
            ours = {sent.id}
            for m in sorted(messages, key=lambda x: x.id):
                if m.reply_to_msg_id in ours:
                    ours.add(m.id)
            messages = [m for m in messages if m.id in ours]
        if mega := next((u for u in message_urls(messages) if is_mega(u)), None):
            return mega
    return None


class ArticleParser(HTMLParser):
    """Text and images inside the element marked articleContent."""

    BLOCKS = {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "blockquote"}

    def __init__(self) -> None:
        super().__init__()
        self.container, self.depth, self.skip = "", 0, 0
        self.text: list[str] = []
        self.images: list[str] = []
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "meta" and a.get("property", "").startswith("og:"):
            self.meta[a["property"]] = a.get("content", "")
        if not self.depth:
            if "articlecontent" in f"{a.get('id', '')} {a.get('class', '')}".lower():
                self.container, self.depth = tag, 1
            return
        self.depth += tag == self.container
        self.skip += tag in ("script", "style")
        if tag in self.BLOCKS:
            self.text.append("\n")
        if tag == "img":
            src = a.get("data-original") or a.get("data-src") or a.get("src", "")
            if src and not src.startswith("data:"):
                self.images.append(src)

    def handle_endtag(self, tag: str) -> None:
        if not self.depth:
            return
        self.skip -= tag in ("script", "style")
        self.depth -= tag == self.container
        if tag in self.BLOCKS:
            self.text.append("\n")

    def handle_data(self, data: str) -> None:
        if self.depth and not self.skip:
            self.text.append(data)


def parse_article(page: str, url: str) -> tuple[list[str], str]:
    """Return (image_urls, caption); falls back to the page's og: tags."""
    parser = ArticleParser()
    parser.feed(page)
    lines = (line.strip() for line in "".join(parser.text).splitlines())
    caption = "\n".join(line for line in lines if line) or parser.meta.get("og:description", "")
    images = parser.images or [u for u in [parser.meta.get("og:image")] if u]
    return list(dict.fromkeys(urljoin(url, i) for i in images)), caption


async def fetch_preview(url: str) -> tuple[str | None, list[str], str]:
    """Open the preview link and return (mega_link, image_urls, caption)."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), headers=AGENT) as s:
        async with s.get(url) as r:
            r.raise_for_status()
            page = await r.text()
    mega = next((u for u in find_urls(unescape(page)) if is_mega(u)), None)
    return (mega, *parse_article(page, url))


async def download_images(urls: list[str], folder: Path, limit: int = 10) -> list[str]:
    """Save up to `limit` preview page images to the job folder."""
    paths: list[str] = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60), headers=AGENT) as s:
        for i, url in enumerate(urls):
            if len(paths) >= limit:
                break
            try:
                async with s.get(url) as r:
                    r.raise_for_status()
                    if not r.content_type.startswith("image/") or (r.content_length or 0) > 10_000_000:
                        continue
                    path = folder / f"web_{i}{'.png' if r.content_type == 'image/png' else '.jpg'}"
                    path.write_bytes(await r.read())
                    paths.append(str(path))
            except aiohttp.ClientError as e:
                log.warning("Preview image failed: %s", e)
    return paths


class QuotaError(Exception):
    """Mega refused the download because the transfer quota is used up."""


async def download_command(url: str, dest: Path, mode: str) -> list[str]:
    """MEGAcmd uses the logged-in account; megatools needs no account."""
    has_cmd = bool(shutil.which("mega-get"))
    if mode != "anonymous" and has_cmd:
        try:
            await run("mega-whoami", timeout=60)
            return ["mega-get", url, str(dest)]
        except RuntimeError:
            log.info("MEGAcmd is not logged in")
    if mode == "account":
        raise NeedsInput("account mode needs MEGAcmd and a login. Open the Mega menu")
    tail = ["--no-progress", "--path", str(dest), url]
    if shutil.which("megatools"):
        return ["megatools", "dl", *tail]
    if shutil.which("megadl"):
        return ["megadl", *tail]
    if mode == "auto" and has_cmd:
        return ["mega-get", url, str(dest)]
    raise NeedsInput("no downloader for account-free mode. Run: apt install megatools")


async def mega_download(url: str, dest: Path, mode: str = "auto") -> list[Path]:
    """Download a Mega link; mode is auto, account or anonymous."""
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    command = await download_command(url, dest, mode)
    try:
        await run(*command, timeout=3600)
    except Exception as e:
        # MEGAcmd may wait silently when over quota, so a timeout counts as quota too.
        if isinstance(e, asyncio.TimeoutError) or "quota" in str(e).lower() or " 509" in str(e):
            with suppress(Exception):
                await run("mega-transfers", "-c", "-a", timeout=30)
            raise QuotaError from e
        raise
    found = (p for p in dest.rglob("*") if p.suffix.lower() in VIDEO_EXT)
    return sorted(found, key=lambda p: [int(x) if x.isdigit() else x.lower()  # 2 before 10
                                        for x in re.split(r"(\d+)", str(p))])
