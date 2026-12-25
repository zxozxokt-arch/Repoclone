"""Caption cleanup. Only text is edited; media is never altered for branding."""
import re
from models import Job

URL_RE = re.compile(r"https?://[^\s<>\"']+")


def clean_text(raw: str, patterns: list[str]) -> str:
    """Drop footer lines that match a pattern, and strip URLs."""
    rules = [re.compile(p, re.I) for p in patterns if p]
    lines = [URL_RE.sub("", ln).rstrip() for ln in raw.splitlines()
             if not any(r.search(ln) for r in rules)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def post_txt(job: Job) -> str:
    """Content of post_<number>.txt."""
    return (f"Post: {job.post_number}\n"
            f"Preview: {job.preview_url or 'Pending'}\n"
            f"Link: {job.resolved_url or 'Pending'}\n\n"
            f"{job.text or 'Pending'}\n")
