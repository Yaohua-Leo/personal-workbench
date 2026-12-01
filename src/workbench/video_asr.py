"""Video subtitle extraction and local GPU/CPU Faster-Whisper transcription."""

from __future__ import annotations

import logging
import re
import tempfile
from pathlib import Path
from typing import Any

from workbench.config import Settings
from workbench.db import WorkbenchDB
from workbench.progress import CancelCheck, OperationCanceled, ProgressCallback, checkpoint, report

logger = logging.getLogger(__name__)

_VTT_TIMESTAMP_RE = re.compile(
    r"^\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}\s*-->\s*\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}"
)
_TAG_RE = re.compile(r"<[^>]+>")
_MODEL_CACHE: dict[tuple[str, str, str], Any] = {}


def parse_subtitle_text(raw_subtitle: str) -> str:
    """Convert raw VTT/SRT subtitle content into deduplicated plain text."""
    lines: list[str] = []
    seen_last = ""
    for raw_line in raw_subtitle.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "WEBVTT" or line.startswith(("Kind:", "Language:", "NOTE")):
            continue
        if line.isdigit() or _VTT_TIMESTAMP_RE.match(line):
            continue
        cleaned = _TAG_RE.sub("", line).strip()
        if not cleaned or cleaned == seen_last:
            continue
        lines.append(cleaned)
        seen_last = cleaned
    return "\n".join(lines)


def resolve_whisper_device(requested_device: str = "auto") -> tuple[str, str]:
    """Select (device, compute_type) preferring CUDA float16 when available."""
    req = requested_device.strip().lower()
    if req == "cpu":
        return "cpu", "int8"

    try:
        import ctranslate2

        cuda_count = ctranslate2.get_cuda_device_count()
        if req == "cuda" or (req == "auto" and cuda_count > 0):
            return "cuda", "float16"
    except Exception as exc:
        logger.debug("CUDA device detection fallback to CPU: %s", exc)

    if req == "cuda":
        raise RuntimeError("配置指定了 WHISPER_DEVICE=cuda，但未检测到可用的 CUDA 设备。")
    return "cpu", "int8"


def _get_whisper_model(model_size: str, device: str, compute_type: str) -> Any:
    key = (model_size, device, compute_type)
    if key not in _MODEL_CACHE:
        from faster_whisper import WhisperModel

        logger.info("Loading faster-whisper model=%s device=%s compute=%s", model_size, device, compute_type)
        _MODEL_CACHE[key] = WhisperModel(model_size, device=device, compute_type=compute_type)
    return _MODEL_CACHE[key]


def extract_subtitles_ytdlp(url: str, work_dir: Path) -> str:
    """Try extracting platform captions/subtitles without downloading video media."""
    import yt_dlp

    work_dir.mkdir(parents=True, exist_ok=True)
    ydl_opts = {
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["zh-Hans", "zh-CN", "zh", "ai-zh", "en"],
        "subtitlesformat": "vtt/srt/best",
        "outtmpl": str(work_dir / "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])
    except Exception as exc:
        logger.debug("yt-dlp subtitle probe failed for %s: %s", url, exc)
        return ""

    for ext in ("*.vtt", "*.srt"):
        files = sorted(work_dir.glob(ext))
        if files:
            raw = files[0].read_text(encoding="utf-8", errors="ignore")
            parsed = parse_subtitle_text(raw)
            if parsed:
                return parsed
    return ""


def download_audio_ytdlp(url: str, work_dir: Path) -> Path:
    """Download best audio track via yt-dlp + ffmpeg."""
    import yt_dlp

    work_dir.mkdir(parents=True, exist_ok=True)
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": str(work_dir / "%(id)s.%(ext)s"),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128",
            }
        ],
        "quiet": True,
        "no_warnings": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        video_id = str(info.get("id") or "audio")
    candidates = sorted(work_dir.glob(f"{video_id}.*"))
    audio_files = [p for p in candidates if p.suffix.lower() in (".mp3", ".m4a", ".wav", ".webm", ".ogg")]
    if not audio_files:
        raise FileNotFoundError(f"未能从视频链接提取音频文件: {url}")
    return audio_files[0]


def transcribe_audio_faster_whisper(
    audio_path: Path,
    *,
    model_size: str = "small",
    device: str = "auto",
) -> str:
    """Transcribe an audio file using faster-whisper."""
    resolved_device, compute_type = resolve_whisper_device(device)
    model = _get_whisper_model(model_size, resolved_device, compute_type)
    segments, _ = model.transcribe(str(audio_path), beam_size=5, vad_filter=True)
    lines = [seg.text.strip() for seg in segments if seg.text and seg.text.strip()]
    return "\n".join(lines)


def transcribe_video_url(
    url: str,
    *,
    audio_cache_dir: Path,
    model_size: str = "small",
    device: str = "auto",
) -> tuple[str, str]:
    """Return (transcript, source) trying subtitles first and faster-whisper ASR second."""
    audio_cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=audio_cache_dir) as tmp_dir:
        tmp_path = Path(tmp_dir)
        subs = extract_subtitles_ytdlp(url, tmp_path)
        if subs:
            return subs, "subtitles"

        audio_path = download_audio_ytdlp(url, tmp_path)
        text = transcribe_audio_faster_whisper(audio_path, model_size=model_size, device=device)
        return text, "faster-whisper"


def transcribe_post(
    db: WorkbenchDB,
    settings: Settings,
    post_id: int,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Transcribe a creator_posts video entry and persist transcript to SQLite."""
    post = db.get_creator_post(post_id)
    if not post:
        raise ValueError(f"未找到作品 ID={post_id}")
    if post.get("transcript") and not force:
        return {"post_id": post_id, "source": "cached", "chars": len(post["transcript"])}

    url = str(post.get("post_url") or "").strip()
    if not url:
        raise ValueError(f"作品 ID={post_id} 缺少 post_url，无法提取视频")

    transcript, source = transcribe_video_url(
        url,
        audio_cache_dir=settings.audio_cache_path,
        model_size=settings.whisper_model_size,
        device=settings.whisper_device,
    )
    if transcript:
        db.update_post_transcript(post_id, transcript)
    return {"post_id": post_id, "source": source, "chars": len(transcript)}


def transcribe_pending_posts(
    db: WorkbenchDB,
    settings: Settings,
    *,
    creator_id: int | None = None,
    limit: int = 10,
    on_progress: ProgressCallback | None = None,
    should_cancel: CancelCheck | None = None,
) -> dict[str, Any]:
    """Batch-transcribe video posts that currently have an empty transcript.

    Cancellation is checked between videos; already-finished transcripts are kept and the
    partial tally is returned with ``canceled=True``.
    """
    db.init_schema()
    pending = db.get_posts_pending_transcript(creator_id=creator_id, limit=limit)
    succeeded = 0
    processed = 0
    canceled = False
    errors: list[dict[str, Any]] = []
    total = len(pending)
    for index, post in enumerate(pending, start=1):
        try:
            checkpoint(should_cancel)
        except OperationCanceled:
            canceled = True
            break
        report(on_progress, index - 1, total, f"转写 {index}/{total}：{str(post.get('title') or post['id'])[:28]}")
        try:
            res = transcribe_post(db, settings, int(post["id"]))
            if res["chars"] > 0:
                succeeded += 1
        except Exception as exc:
            logger.warning("Transcription failed for post %s: %s", post["id"], exc)
            errors.append({"post_id": post["id"], "title": post.get("title", ""), "error": str(exc)})
        processed += 1
    report(on_progress, processed, total, "已取消" if canceled else "完成")
    return {
        "checked": total,
        "processed": processed,
        "transcribed": succeeded,
        "errors": errors,
        "canceled": canceled,
    }
