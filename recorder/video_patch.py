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

QUALITY_PATCH_SDK_URLS = (
    "# Patched by recorder.video_patch: prefer origin/or4 and strictly block audio-only (ao)",
    "if isinstance(sdk_data, dict):",
    "    sdk_data = {k: v for k, v in sdk_data.items() if str(k).lower() != 'ao'}",
    "    _pref_rank = {'origin': 100, 'or4': 95, 'uhd_60': 90, 'hd_60': 85, 'hd': 80, 'sd1': 60, 'sd2': 55, 'sd': 50, 'ld': 40}",
    "    for _q in sorted(sdk_data.keys(), key=lambda _k: _pref_rank.get(str(_k).lower(), 10), reverse=True):",
    "        _main = (sdk_data.get(_q) or {}).get('main') or {}",
    "        self._add_live_url_candidate(candidates, _main.get('flv'))",
    "        self._add_live_url_candidate(candidates, _main.get('hls') or _main.get('m3u8'))",
    "    if candidates:",
    "        _flv_pull = stream_url.get('flv_pull_url', {})",
    "        for _k in ('FULL_HD1', 'HD1', 'SD2', 'SD1'):",
    "            self._add_live_url_candidate(candidates, _flv_pull.get(_k))",
    "        self._add_live_url_candidate(candidates, stream_url.get('hls_pull_url'))",
    "        self._add_live_url_candidate(candidates, stream_url.get('rtmp_pull_url'))",
    "        return candidates",
)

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

FAST_ROOM_PROBE_APPEND = '''

# Patched by recorder.video_patch (fast_room_probe): direct TikTok room API first, rate-guarded TikRec fallback
import os as _vp_os
import time as _vp_time

_VP_ORIG_GET_ROOM_ID = TikTokAPI.get_room_id_from_user
_VP_LAST_TIKREC_TS = {}
_VP_DIRECT_POLL_COUNT = {}


def _vp_fast_get_room_id_from_user(self, user: str) -> str | None:
    u_key = str(user or "").strip().lstrip("@").lower()
    cnt = _VP_DIRECT_POLL_COUNT.get(u_key, 0) + 1
    _VP_DIRECT_POLL_COUNT[u_key] = cnt
    now = _vp_time.time()
    min_tikrec_gap = max(30, int(_vp_os.environ.get("TIKREC_MIN_GAP_SEC", "45")))

    direct_offline = False
    try:
        resp = self.http_client.get(
            f"{self.API_URL}?aid=1988&app_name=tiktok_web&device_platform=web_pc&sourceType=54&uniqueId={u_key}",
            headers={"Referer": f"https://www.tiktok.com/@{u_key}/live"},
            timeout=10,
        )
        if resp.status_code == 200 and resp.content:
            body = resp.json()
            data = body.get("data") if isinstance(body, dict) else None
            if isinstance(data, dict):
                lr = data.get("liveRoom") or {}
                usr = data.get("user") or {}
                rid = str(lr.get("roomId") or usr.get("roomId") or "").strip()
                st = lr.get("status")
                if st in (2, 3, "2", "3") and rid.isdigit() and rid != "0":
                    return rid
                if (usr.get("id") or usr.get("uid") or usr.get("uniqueId")) and st in (4, "4", 0, "0", None):
                    direct_offline = True
    except Exception:
        pass

    last_tr = _VP_LAST_TIKREC_TS.get(u_key, 0.0)
    if direct_offline and (cnt % 4 != 0) and (now - last_tr) < 55:
        return None

    if (now - last_tr) < min_tikrec_gap:
        return None

    _VP_LAST_TIKREC_TS[u_key] = now
    return _VP_ORIG_GET_ROOM_ID(self, user)


TikTokAPI.get_room_id_from_user = _vp_fast_get_room_id_from_user
'''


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
    """Non-destructively prefer origin/or4 and skip audio-only (ao), supporting current get_live_urls and legacy layouts."""
    api_path = os.path.join(base_dir, "src", "core", "tiktok_api.py")
    if not os.path.exists(api_path):
        return
    try:
        with open(api_path, "r", encoding="utf-8") as f:
            src = f.read()
        changed = False
        if "strictly block audio-only (ao)" not in src and "prefer origin/or4" not in src:
            # Current upstream layout: sdk_data = json.loads(sdk_data_str).get("data", {}) inside get_live_urls
            m_new = re.search(
                r"^([ \t]*)(sdk_data\s*=\s*json\.loads\([^\n]+\)\.get\(\s*['\"]data['\"]\s*,\s*\{\s*\}\s*\)\s*\n)",
                src,
                re.M,
            )
            if m_new:
                indent = m_new.group(1)
                injected = "".join(f"{indent}{line}\n" for line in QUALITY_PATCH_SDK_URLS)
                src = src[:m_new.end()] + injected + src[m_new.end():]
                changed = True
                print("[video_patch] Applied origin/or4 quality guard (no ao) inside get_live_urls", flush=True)
            else:
                m_old = re.search(
                    r"^([ \t]*)(data\s*=\s*json\.loads\([^\n]+\)\[\s*['\"]data['\"]\s*\]\s*\n)",
                    src,
                    re.M,
                )
                if m_old:
                    before = src[:m_old.start()]
                    defs = re.findall(r"def\s+([a-zA-Z0-9_]+)\s*\(", before)
                    func_name = defs[-1] if defs else ""
                    patch_lines = QUALITY_PATCH_CANDIDATES if "candidate" in func_name.lower() else (
                        QUALITY_PATCH_SINGLE if func_name == "get_live_url" else None
                    )
                    if patch_lines:
                        indent = m_old.group(1)
                        injected = "".join(f"{indent}{line}\n" for line in patch_lines)
                        src = src[:m_old.end()] + injected + src[m_old.end():]
                        changed = True
                        print(f"[video_patch] Applied legacy origin/or4 quality guard inside {func_name}", flush=True)
                else:
                    print("[video_patch] Upstream tiktok_api.py quality layout unrecognized (safe default preserved).", flush=True)

        if "fast_room_probe" not in src:
            src = src.rstrip() + FAST_ROOM_PROBE_APPEND
            changed = True
            print("[video_patch] Appended fast direct room probe with rate-guarded TikRec fallback -> tiktok_api.py", flush=True)

        if changed:
            compile(src, api_path, "exec")
            with open(api_path, "w", encoding="utf-8") as f:
                f.write(src)
    except Exception as exc:
        print(f"[video_patch] Skipped tiktok_api.py patch safely: {exc}", flush=True)


def patch_fast_polling(base_dir: str = "tiktok-live-recorder") -> None:
    """Reduce offline poll sleep from 60s -> FAST_POLL_SEC (15s) and retryable backoff from 120s -> FAST_RETRY_SEC (20s)."""
    rec_path = os.path.join(base_dir, "src", "core", "tiktok_recorder.py")
    if not os.path.exists(rec_path):
        return
    try:
        with open(rec_path, "r", encoding="utf-8") as f:
            src = f.read()
        if "FAST_POLL_SEC" in src:
            return
        patched = src
        patched = patched.replace(
            "time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)",
            "time.sleep(max(8, int(__import__('os').environ.get('FAST_POLL_SEC', '15'))))",
        )
        patched = patched.replace(
            "time.sleep(TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE)",
            "time.sleep(max(10, int(__import__('os').environ.get('FAST_RETRY_SEC', '20'))))",
        )
        patched = patched.replace(
            "self._stopped_while_waiting(\n                                TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE\n                            )",
            "self._stopped_while_waiting(\n                                max(10, int(__import__('os').environ.get('FAST_RETRY_SEC', '20')))\n                            )",
        )
        patched = patched.replace(
            'f"Waiting {self.automatic_interval} minutes before recheck\\n"',
            'f"Waiting {max(8, int(__import__(\'os\').environ.get(\'FAST_POLL_SEC\', \'15\')))}s before recheck\\n"',
        )
        if patched != src:
            compile(patched, rec_path, "exec")
            with open(rec_path, "w", encoding="utf-8") as f:
                f.write(patched)
            print("[video_patch] Applied 15s fast-poll & 20s fast-retry patch -> tiktok_recorder.py", flush=True)
        else:
            print("[video_patch] tiktok_recorder.py poll lines unchanged (default preserved).", flush=True)
    except Exception as exc:
        print(f"[video_patch] Skipped fast-polling patch safely: {exc}", flush=True)


def main() -> None:
    patch_video_management()
    patch_stream_quality_guard()
    patch_fast_polling()


if __name__ == "__main__":
    main()
