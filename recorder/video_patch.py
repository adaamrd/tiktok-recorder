import os
import re

VIDEO_MANAGEMENT_NOOP = '''from utils.logger_manager import logger


class VideoManagement:
    @staticmethod
    def convert_flv_to_mp4(file, *args, **kwargs):
        # Remux is performed once by recorder.media after sealing the raw FLV.
        logger.info(f"Skipping inner remux for {file}; handled once by unified media pipeline.")
'''

QUALITY_PATCH_SNIPPET = '''
        # Patched by recorder.video_patch: prefer origin/or4 and block audio-only (ao)
        _pref = ("origin", "or4", "uhd_60", "hd_60", "hd", "sd", "ld")
        for _q in _pref:
            if isinstance(data, dict) and _q in data and _q != "ao":
                _main = (data.get(_q) or {}).get("main") or {}
                _flv = _main.get("flv") or _main.get("hls")
                if _flv:
                    return _flv
'''


def patch_video_management(base_dir: str = "tiktok-live-recorder") -> None:
    targets = [
        os.path.join(base_dir, "src", "utils", "video_management.py"),
        os.path.join(base_dir, "src", "core", "video_management.py"),
    ]
    for path in targets:
        if os.path.isdir(os.path.dirname(path)):
            with open(path, "w", encoding="utf-8") as f:
                f.write(VIDEO_MANAGEMENT_NOOP)
            print(f"[video_patch] Patched no-op VideoManagement -> {path}", flush=True)


def patch_stream_quality_guard(base_dir: str = "tiktok-live-recorder") -> None:
    """Non-destructively prefer origin/or4 and skip audio-only (ao) if upstream matches."""
    api_path = os.path.join(base_dir, "src", "core", "tiktok_api.py")
    if not os.path.exists(api_path):
        return
    try:
        with open(api_path, "r", encoding="utf-8") as f:
            src = f.read()
        if "Patched by recorder.video_patch" in src:
            return
        # Match typical upstream line: data = json.loads(...)['data'] inside get_live_url
        pattern = r"(data\s*=\s*json\.loads\([^\n]+\)\[\s*['\"]data['\"]\s*\]\s*\n)"
        if not re.search(pattern, src):
            print("[video_patch] Upstream tiktok_api.py layout unchanged (origin default preserved).", flush=True)
            return
        patched = re.sub(pattern, r"\1" + QUALITY_PATCH_SNIPPET, src, count=1)
        compile(patched, api_path, "exec")
        with open(api_path, "w", encoding="utf-8") as f:
            f.write(patched)
        print("[video_patch] Applied origin/or4 quality guard (no ao) to tiktok_api.py", flush=True)
    except Exception as exc:
        print(f"[video_patch] Skipped quality guard safely: {exc}", flush=True)


def main() -> None:
    patch_video_management()
    patch_stream_quality_guard()


if __name__ == "__main__":
    main()
