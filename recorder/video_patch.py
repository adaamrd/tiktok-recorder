import os
import re

VIDEO_MANAGEMENT_APPEND = '''

# Patched by recorder.video_patch: keep download_hls_stream & wait_for_file_release intact,
# and disable inner remux so recorder.media performs one verified atomic FastStart remux.
def _unified_noop_convert(file, *args, **kwargs):
    logger.info(f"Skipping inner remux for {file}; handled once by unified media pipeline.")


VideoManagement.convert_to_mp4 = staticmethod(_unified_noop_convert)
VideoManagement.convert_flv_to_mp4 = staticmethod(_unified_noop_convert)
'''

QUALITY_PATCH_SINGLE = (
    "# Patched by recorder.video_patch: prefer origin/or4 and block audio-only (ao)",
    "_pref = ('origin', 'or4', 'uhd_60', 'hd_60', 'hd', 'sd', 'ld')",
    "if isinstance(data, dict):",
    "    for _q in _pref:",
    "        if _q in data and _q != 'ao':",
    "            _main = (data.get(_q) or {}).get('main') or {}",
    "            _flv = _main.get('flv') or _main.get('hls')",
    "            if _flv:",
    "                return _flv",
)

QUALITY_PATCH_CANDIDATES = (
    "# Patched by recorder.video_patch: prefer origin/or4 list and block audio-only (ao)",
    "_pref = ('origin', 'or4', 'uhd_60', 'hd_60', 'hd', 'sd', 'ld')",
    "if isinstance(data, dict):",
    "    _cands = []",
    "    for _q in _pref:",
    "        if _q in data and _q != 'ao':",
    "            _main = (data.get(_q) or {}).get('main') or {}",
    "            for _k in ('flv', 'hls'):",
    "                _u = _main.get(_k)",
    "                if _u and _u not in _cands:",
    "                    _cands.append(_u)",
    "    if _cands:",
    "        return _cands",
)


def patch_video_management(base_dir: str = "tiktok-live-recorder") -> None:
    targets = [
        os.path.join(base_dir, "src", "utils", "video_management.py"),
        os.path.join(base_dir, "src", "core", "video_management.py"),
    ]
    for path in targets:
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        if "Patched by recorder.video_patch" in src:
            continue
        patched = src.rstrip() + VIDEO_MANAGEMENT_APPEND
        compile(patched, path, "exec")
        with open(path, "w", encoding="utf-8") as f:
            f.write(patched)
        print(f"[video_patch] Appended non-destructive convert_to_mp4/convert_flv_to_mp4 no-op -> {path}", flush=True)


def patch_stream_quality_guard(base_dir: str = "tiktok-live-recorder") -> None:
    """Non-destructively prefer origin/or4 and skip audio-only (ao), respecting single vs list return."""
    api_path = os.path.join(base_dir, "src", "core", "tiktok_api.py")
    if not os.path.exists(api_path):
        return
    try:
        with open(api_path, "r", encoding="utf-8") as f:
            src = f.read()
        if "Patched by recorder.video_patch" in src:
            return
        pattern = re.compile(r"^([ \t]*)(data\s*=\s*json\.loads\([^\n]+\)\[\s*['\"]data['\"]\s*\]\s*\n)", re.M)
        m = pattern.search(src)
        if not m:
            print("[video_patch] Upstream tiktok_api.py layout unchanged (origin default preserved).", flush=True)
            return
        before = src[:m.start()]
        defs = re.findall(r"def\s+([a-zA-Z0-9_]+)\s*\(", before)
        func_name = defs[-1] if defs else ""
        if "candidate" in func_name.lower():
            patch_lines = QUALITY_PATCH_CANDIDATES
        elif func_name == "get_live_url":
            patch_lines = QUALITY_PATCH_SINGLE
        else:
            print(f"[video_patch] Skipped quality guard on unknown method '{func_name}' (safe default preserved).", flush=True)
            return
        indent = m.group(1)
        injected = "".join(f"{indent}{line}\n" for line in patch_lines)
        patched = src[:m.end()] + injected + src[m.end():]
        compile(patched, api_path, "exec")
        with open(api_path, "w", encoding="utf-8") as f:
            f.write(patched)
        print(f"[video_patch] Applied origin/or4 quality guard (no ao) inside {func_name}", flush=True)
    except Exception as exc:
        print(f"[video_patch] Skipped quality guard safely: {exc}", flush=True)


def main() -> None:
    patch_video_management()
    patch_stream_quality_guard()


if __name__ == "__main__":
    main()
