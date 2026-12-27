"""ffprobe inspection and streamable MP4 preparation."""
import asyncio
import json
import struct
from dataclasses import dataclass
from pathlib import Path

from models import NeedsInput

MAX_BYTES = 2_000_000_000  # Telegram limit for non-premium accounts


@dataclass
class VideoInfo:
    width: int
    height: int
    duration: float
    vcodec: str
    acodec: str | None
    pix_fmt: str


async def run(*args: str, timeout: int = 7200) -> bytes:
    """Run a command without a shell and return stdout."""
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    if proc.returncode:
        raise RuntimeError(f"{args[0]} failed: {(out[-300:] + err[-300:]).decode(errors='replace')}")
    return out


async def probe(path: Path) -> VideoInfo:
    """Read video metadata with ffprobe."""
    data = json.loads(await run("ffprobe", "-v", "error", "-print_format", "json",
                                "-show_streams", "-show_format", str(path)))
    video = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    if not video:
        raise NeedsInput(f"No video stream in {path.name}")
    audio = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    rotation = next((d["rotation"] for d in video.get("side_data_list", []) if "rotation" in d),
                    video.get("tags", {}).get("rotate", 0))
    w, h = video["width"], video["height"]
    if abs(int(float(rotation))) % 180 == 90:
        w, h = h, w
    return VideoInfo(w, h, float(data["format"].get("duration", 0)), video["codec_name"],
                     audio["codec_name"] if audio else None, video.get("pix_fmt", ""))


def is_faststart(path: Path) -> bool:
    """True if the MP4 moov atom comes before mdat."""
    with path.open("rb") as f:
        while len(head := f.read(8)) == 8:
            size, kind = struct.unpack(">I4s", head)
            if kind in (b"moov", b"mdat"):
                return kind == b"moov"
            skip = struct.unpack(">Q", f.read(8))[0] - 16 if size == 1 else size - 8
            if skip < 0:
                break
            f.seek(skip, 1)
    return False


async def ensure_streamable(src: Path) -> tuple[Path, VideoInfo, Path]:
    """Return (H.264/AAC faststart MP4, info, thumbnail); remux or transcode only if needed."""
    info = await probe(src)
    if info.pix_fmt.startswith(("yuva", "gbrap")) or info.pix_fmt in {"rgba", "argb", "bgra", "abgr"}:
        raise NeedsInput(f"{src.name} is transparent; H.264 would destroy it. Post it manually.")
    video_ok = info.vcodec == "h264" and info.pix_fmt in ("yuv420p", "yuvj420p")
    audio_ok = info.acodec in (None, "aac")
    out = src
    if not (video_ok and audio_ok and src.suffix.lower() == ".mp4" and is_faststart(src)):
        out = src.with_name(src.name + ".stream.mp4")
        v = ["-c:v", "copy"] if video_ok else [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
        a = ["-c:a", "copy"] if audio_ok else ["-c:a", "aac", "-b:a", "160k"]
        await run("ffmpeg", "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                  *v, *a, "-movflags", "+faststart", str(out))
        info = await probe(out)
    if out.stat().st_size > MAX_BYTES:
        raise NeedsInput(f"{src.name} is larger than 2 GB")
    thumb = out.with_name(out.name + ".jpg")
    await run("ffmpeg", "-y", "-ss", str(min(1.0, info.duration / 2)), "-i", str(out), "-frames:v", "1",
              "-vf", "scale=320:320:force_original_aspect_ratio=decrease", str(thumb))
    return out, info, thumb
