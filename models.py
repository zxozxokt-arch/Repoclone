"""Shared job model (see job.schema.json)."""
import shutil
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


# Telegram ID of the admin whose data is being handled; None means everyone.
OWNER: ContextVar[int | None] = ContextVar("owner", default=None)


class NeedsInput(Exception):
    """The job cannot continue without the admin."""


@dataclass
class Job:
    """One source post moving through the pipeline."""
    source_chat: int
    source_msg_ids: list[int]
    text: str = ""
    preview_url: str | None = None
    resolved_url: str | None = None
    is_mega_link: bool = False
    post_number: int = 0          # internal queue ID
    repeat_of: int = 0            # post number it was published as before
    cleared: bool = False         # history cleared: may be queued again as a repeat
    owner: int = 0                # admin who owns this job
    number: int = 0               # public post number, set when first published
    photos: list[str] = field(default_factory=list)
    selected: list[int] = field(default_factory=list)  # 1-based photo indices
    done: list[str] = field(default_factory=list)      # sent parts, so retries do not repost
    route: str = "all"            # all | mega
    status: str = "new"           # new|awaiting_approval|approved|published|skipped|pending|failed
    approved: bool = False
    attempts: int = 0
    next_try: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialise to the JSON job payload."""
        return asdict(self)

    def selected_photos(self) -> list[str]:
        """Paths of the chosen preview photos."""
        return [self.photos[i - 1] for i in self.selected if 0 < i <= len(self.photos)]

    def discard_files(self, data_dir: Path) -> None:
        """Delete downloads; a later retry fetches the preview again."""
        shutil.rmtree(data_dir / str(self.post_number), ignore_errors=True)
        self.photos, self.selected = [], []
        if "preview" in self.done:
            self.done.remove("preview")

    def retry(self) -> None:
        """Re-queue the job from the right stage."""
        self.status = "approved" if self.approved else "new"
        self.attempts, self.next_try, self.error = 0, 0.0, None
