"""Best-effort ffmpeg Ogg/Opus transcoding for voice delivery."""

import contextlib
import logging
import os
import subprocess
import tempfile
import uuid

logger = logging.getLogger(__name__)


def transcode_to_ogg_opus(path: str, *, bitrate: str = "32k", timeout: int = 60,
                          output_path: str | None = None) -> str | None:
    """Best-effort ffmpeg transcode to Ogg/Opus (voip-tuned) for native voice bubbles: the written
    ``.ogg`` path (a NEW temp file unless ``output_path`` is given; caller cleans up), or None when
    ffmpeg is missing/fails. ``output_path`` may equal ``path`` (in-place container repair) — the
    encode goes through a sidecar so a failed run never truncates the source. An occupied
    ``output_path`` that is not ``path`` is never overwritten or unlinked: the encode goes to a
    unique sibling instead, so an unrelated ``notes.ogg`` beside a requested ``notes.mp3`` survives.
    Blocking (to_thread)."""
    import shutil as _shutil
    ffmpeg = _shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    owned_destination = output_path is None
    if output_path is None:
        fd, destination = tempfile.mkstemp(prefix="voice_transcode_", suffix=".ogg")
        os.close(fd)
    else:
        destination = output_path
    in_place = os.path.abspath(str(path)) == os.path.abspath(destination)
    # Preserve an occupied derived destination (not the in-place source): write a unique sibling.
    if not owned_destination and not in_place and os.path.lexists(destination):
        base, ext = os.path.splitext(destination)
        destination = f"{base}.{uuid.uuid4().hex}{ext or '.ogg'}"
    # Always encode to a uniquely owned temp file beside the destination, then atomically rename;
    # a failed or partial encode only ever removes that temp file, never an occupied destination.
    parent = os.path.dirname(os.path.abspath(destination)) or tempfile.gettempdir()
    try:
        fd, work_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(destination)}.", suffix=".tmp.ogg", dir=parent)
        os.close(fd)
    except OSError:
        logger.warning("Could not create transcode temp beside %s", destination, exc_info=True)
        if owned_destination:
            with contextlib.suppress(OSError):
                os.unlink(destination)
        return None
    try:
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-i", str(path),
             "-acodec", "libopus", "-ac", "1", "-b:a", bitrate, "-vbr", "on",
             "-application", "voip", "-compression_level", "10", "-f", "ogg", work_path],
            capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, check=False)
        if result.returncode == 0 and os.path.getsize(work_path) > 0:
            os.replace(work_path, destination)
            return destination
        logger.warning("ffmpeg Ogg/Opus transcode of %s failed (returncode=%s): %s", path, result.returncode,
                       (result.stderr or b"").decode("utf-8", errors="replace")[:500])
    except Exception:
        logger.warning("voice transcode to Ogg/Opus failed for %s", path, exc_info=True)
    with contextlib.suppress(OSError):
        os.unlink(work_path)
    if owned_destination:
        with contextlib.suppress(OSError):
            os.unlink(destination)
    return None
