"""Environment-only configuration."""
import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str
    session: str
    bot_token: str
    admin_ids: tuple[int, ...]  # owners; the first one is the primary
    source: int
    main: int
    mega: int
    approval: bool
    photo_count: int
    photos_as_file: bool
    max_attempts: int
    data_dir: Path
    preview_hosts: frozenset[str]
    footer_patterns: list[str]
    resolver_bot: str
    resolver_timeout: int


def _chat(name: str) -> int:
    """Optional channel ID; 0 when empty or not a number."""
    value = os.environ.get(name, "").strip()
    return int(value) if value.lstrip("-").isdigit() else 0


def load() -> Settings:
    """Read .env; a missing required value raises KeyError."""
    load_dotenv()
    env = os.environ
    return Settings(
        api_id=int(env["API_ID"]), api_hash=env["API_HASH"],
        session=env.get("SESSION_STRING", ""), bot_token=env["BOT_TOKEN"],
        admin_ids=tuple(int(x) for x in env["ADMIN_ID"].split(",") if x.strip()),
        source=_chat("SOURCE_CHANNEL"), main=_chat("MAIN_CHANNEL"), mega=_chat("MEGA_CHANNEL"),
        approval=env.get("APPROVAL", "true").lower() == "true",
        photo_count=int(env.get("PHOTO_COUNT", "2")),
        photos_as_file=env.get("PHOTOS_AS_FILE", "false").lower() == "true",
        max_attempts=int(env.get("MAX_ATTEMPTS", "5")),
        data_dir=Path(env.get("DATA_DIR", "data")),
        preview_hosts=frozenset(env.get("PREVIEW_HOSTS", "justpaste.it").split(",")),
        footer_patterns=env.get(
            "FOOTER_PATTERNS",
            r"backup (link|channel);;disclaimer;;join (our|us);;promo;;subscribe",
        ).split(";;"),
        resolver_bot=env.get("RESOLVER_BOT", "").strip(),
        resolver_timeout=int(env.get("RESOLVER_TIMEOUT", "90")),
    )
