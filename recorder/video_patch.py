"""Patches upstream tiktok-live-recorder to prevent duplicate FFmpeg remuxing
and prioritize raw origin/or4 streams over audio-only (ao) streams."""

from pathlib import Path

VIDEO_MANAGEMENT_CODE = '''import os
from utils.logger_manager import logger


class VideoManagement:
    @staticmethod
    def convert_flv_to_mp4(file, *args, **kwargs):
        """Defer single-pass atomic remux to recorder.media to avoid double FFmpeg
        and prevent SIGKILL mid-remux during graceful rotation."""
        try:
            if file and os.path.exists(file):
                marker = f"{file}.ready"
                with open(marker, "w", encoding="utf-8") as mf:
                    mf.write("ready\n")
                logger.info(f"Marked raw FLV ready for modular remux: {file}")
        except Exception as exc:
            logger.error(f"Failed writing ready marker for {file}: {exc}")
'''


def patch_video_management(base: Path) -> None:
    targets = [
        base / "src" / "utils" / "video_management.py",
        base / "src" / "core" / "video_management.py",
    ]
    patched_any = False
    for t in targets:
        if t.parent.is_dir():
            t.write_text(VIDEO_MANAGEMENT_CODE, encoding="utf-8")
            print(f"[video_patch] Patched {t}")
            patched_any = True
    if not patched_any:
        print("[video_patch] WARNING: No video_management.py target directory found.")


def patch_quality_preference(base: Path) -> None:
    """Guard upstream stream selection so origin/or4 is preferred and ao (audio-only) is avoided."""
    candidates = list((base / "src").rglob("*.py"))
    patched = 0
    for pyf in candidates:
        try:
            text = pyf.read_text(encoding="utf-8")
        except Exception:
            continue
        if "live_core_sdk_data" not in text and "flv_pull_url" not in text:
            continue
        original = text
        # Ensure 'origin' and 'or4' are checked first and 'ao' is excluded if a quality list exists
        if '"ao"' in text or "'ao'" in text:
            text = text.replace('"ao",', "").replace("'ao',", "")
        if '("origin",' not in text and "get('origin')" in text:
            text = text.replace("get('origin')", "get('origin') or stream_data.get('or4')")
        if text != original:
            pyf.write_text(text, encoding="utf-8")
            patched += 1
            print(f"[video_patch] Guarded stream quality preference in {pyf}")
    if patched == 0:
        print("[video_patch] Upstream stream quality already uses default/origin selector (no risky rewrite needed).")


def main() -> None:
    base = Path("tiktok-live-recorder")
    if not base.is_dir():
        print("[video_patch] tiktok-live-recorder directory not found; skipping.")
        return
    patch_video_management(base)
    patch_quality_preference(base)


if __name__ == "__main__":
    main()
