import json
import os
import shutil
import subprocess
import threading
import time
import traceback
from datetime import datetime

from recorder.config import (
    ICONS,
    MIN_VIDEO_BYTES,
    REMOTE_VERIFY_RATIO,
    REPO,
    SESSION_WINDOW_SEC,
    iraq_now_str,
)
from recorder.media import (
    find_raw_file,
    generate_sprite_sheet,
    remux_flv_to_mp4,
    strict_verify_mp4,
    strip_raw_suffix,
)
from recorder.player_builder import build_html, load_and_merge_events, write_ass


def _parse_iso_ts(iso_str: str | None) -> float:
    if not iso_str:
        return 0.0
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _read_guest_meta(u_dir: str) -> str | None:
    meta_p = os.path.join(u_dir, ".guest_meta.json")
    if not os.path.exists(meta_p):
        return None
    try:
        with open(meta_p, "r", encoding="utf-8") as f:
            return (json.load(f) or {}).get("guest_of") or None
    except Exception:
        return None


def verify_remote_asset(tag: str, asset_name: str, expected_local_size: int) -> bool:
    if expected_local_size <= 0:
        return False
    try:
        r = subprocess.run(
            ["gh", "release", "view", tag, "--json", "assets"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return False
        assets = json.loads(r.stdout).get("assets") or []
        min_ok = int(expected_local_size * REMOTE_VERIFY_RATIO)
        for a in assets:
            if a.get("name") == asset_name:
                r_sz = int(a.get("size") or 0)
                r_st = a.get("state", "uploaded")
                if r_st == "uploaded" and r_sz >= max(1, min_ok):
                    return True
        return False
    except Exception:
        return False


def ensure_release(tag: str, title_str: str, notes_str: str) -> bool:
    vr = subprocess.run(["gh", "release", "view", tag], capture_output=True, text=True, timeout=30)
    if vr.returncode == 0:
        subprocess.run(
            ["gh", "release", "edit", tag, "--notes", notes_str],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return True
    cr = subprocess.run(
        ["gh", "release", "create", tag, "--latest", "--title", title_str, "--notes", notes_str],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return cr.returncode == 0


def upload_asset_with_retry(tag: str, filepath: str, verify_size: bool = True, retries: int = 3) -> bool:
    if not filepath or not os.path.exists(filepath) or os.path.getsize(filepath) <= 0:
        return False
    fname = os.path.basename(filepath)
    fsize = os.path.getsize(filepath)
    for attempt in range(1, retries + 1):
        up = subprocess.run(
            ["gh", "release", "upload", tag, filepath, "--clobber"],
            capture_output=True,
            text=True,
            timeout=1800,
        )
        if up.returncode == 0:
            if not verify_size or verify_remote_asset(tag, fname, fsize):
                return True
        time.sleep(4 * attempt)
    return False


class ReleaseManager:
    def __init__(self, state: dict, state_lock: threading.Lock, guest_hunter=None):
        self.state = state
        self.state_lock = state_lock
        self.guest_hunter = guest_hunter
        self.upload_lock = threading.Lock()
        self.upload_threads: list[threading.Thread] = []
        self.session_tags: dict[str, tuple[str, float]] = {}

    def _clean_prefix(self, u: str, base_prefix: str) -> str:
        st = self.state[u]
        clean_base = os.path.basename(base_prefix).replace(f"TK_{u}_", "stream_").replace(u, "stream")
        return os.path.join(st["dir"], clean_base)

    def get_or_reuse_session_tag(self, u: str) -> str:
        now = time.time()
        cached = self.session_tags.get(u)
        if cached and (now - cached[1]) <= SESSION_WINDOW_SEC:
            return cached[0]

        prefix = f"v-{u}-"
        try:
            r = subprocess.run(
                ["gh", "release", "list", "--limit", "25", "--json", "tagName,publishedAt"],
                capture_output=True,
                text=True,
                timeout=25,
            )
            if r.returncode == 0 and r.stdout.strip():
                for item in json.loads(r.stdout):
                    tag = item.get("tagName", "")
                    if not tag.startswith(prefix):
                        continue
                    vr = subprocess.run(
                        ["gh", "release", "view", tag, "--json", "assets,publishedAt"],
                        capture_output=True,
                        text=True,
                        timeout=25,
                    )
                    if vr.returncode != 0 or not vr.stdout.strip():
                        continue
                    vdata = json.loads(vr.stdout)
                    assets = vdata.get("assets") or []
                    if not any(a.get("name", "").endswith(".mp4") for a in assets):
                        continue
                    latest_ts = _parse_iso_ts(vdata.get("publishedAt"))
                    for a in assets:
                        latest_ts = max(latest_ts, _parse_iso_ts(a.get("updatedAt")))
                    ts_part = tag[len(prefix):]
                    if latest_ts <= 0 and ts_part.isdigit():
                        latest_ts = float(int(ts_part))
                    if (now - latest_ts) <= SESSION_WINDOW_SEC:
                        self.session_tags[u] = (tag, now)
                        return tag
                    break
        except Exception:
            pass

        fresh = f"v-{u}-{int(now)}"
        self.session_tags[u] = (fresh, now)
        return fresh

    def _build_unified_playlist(
        self,
        tag: str,
        u_dir: str,
        current_mp4_name: str,
        current_thumb_name: str,
        current_events: list[dict],
    ) -> list[dict]:
        assets = []
        try:
            vr = subprocess.run(
                ["gh", "release", "view", tag, "--json", "assets"],
                capture_output=True,
                text=True,
                timeout=25,
            )
            if vr.returncode == 0 and vr.stdout.strip():
                assets = json.loads(vr.stdout).get("assets") or []
        except Exception:
            assets = []

        asset_names = {a.get("name", "") for a in assets}
        mp4_names = sorted({n for n in asset_names if n.endswith(".mp4")} | {current_mp4_name})

        pl_dir = os.path.join(u_dir, "pl_tmp")
        shutil.rmtree(pl_dir, ignore_errors=True)
        os.makedirs(pl_dir, exist_ok=True)

        parts: list[dict] = []
        try:
            for idx, mname in enumerate(mp4_names):
                bname = mname[:-4]
                v_url = f"https://github.com/{REPO}/releases/download/{tag}/{mname}"
                t_name = bname + "_thumbs.jpg"
                has_thumb = (
                    (mname == current_mp4_name and os.path.exists(os.path.join(u_dir, current_thumb_name)))
                    or (t_name in asset_names)
                )
                t_url = f"https://github.com/{REPO}/releases/download/{tag}/{t_name}" if has_thumb else ""

                if mname == current_mp4_name:
                    evs = current_events
                else:
                    jl_name = bname + ".jsonl"
                    j_name = bname + ".json"
                    s_name = bname + ".srt"
                    dl_targets = [n for n in (jl_name, j_name, s_name) if n in asset_names]
                    for dn in dl_targets:
                        subprocess.run(
                            ["gh", "release", "download", tag, "-p", dn, "-D", pl_dir, "--clobber"],
                            check=False,
                            timeout=60,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    evs = load_and_merge_events(
                        jsonl_path=os.path.join(pl_dir, jl_name),
                        json_path=os.path.join(pl_dir, j_name),
                        srt_path=os.path.join(pl_dir, s_name),
                    )
                parts.append({"part": idx + 1, "video_url": v_url, "thumb_url": t_url, "events": evs})
        finally:
            shutil.rmtree(pl_dir, ignore_errors=True)
        return parts

    def _salvage_raw_file(self, u: str, raw_path: str) -> bool:
        if not raw_path or not os.path.exists(raw_path) or os.path.getsize(raw_path) < MIN_VIDEO_BYTES:
            return False
        tag = self.get_or_reuse_session_tag(u)
        title_str = f"⚠️ نسخة خام احتياطية {u} ({iraq_now_str()})"
        notes_str = f"ملف البث الخام الأصلي لحساب `{u}` (توقيت العراق `{iraq_now_str()}`)."
        if not ensure_release(tag, title_str, notes_str):
            return False
        self.session_tags[u] = (tag, time.time())

        base_p = strip_raw_suffix(raw_path) or os.path.splitext(raw_path)[0]
        ext_bak = "_RAW_BACKUP.ts" if raw_path.endswith("_hls.ts") else "_RAW_BACKUP.flv"
        salvage_path = base_p + ext_bak
        try:
            shutil.copyfile(raw_path, salvage_path)
        except Exception:
            salvage_path = raw_path

        ok = upload_asset_with_retry(tag, salvage_path, verify_size=True, retries=3)
        if ok:
            side_ok = True
            for ext in (".jsonl", ".json", ".srt", ".ass"):
                sf = base_p + ext
                if os.path.exists(sf) and os.path.getsize(sf) > 0:
                    if not upload_asset_with_retry(tag, sf, verify_size=True, retries=3):
                        side_ok = False
            if side_ok:
                with self.state_lock:
                    if u in self.state:
                        self.state[u]["uploaded"].add(base_p)
                for p in (salvage_path, raw_path, base_p + ".jsonl", base_p + ".json", base_p + ".srt", base_p + ".ass"):
                    if p and os.path.exists(p):
                        try:
                            os.remove(p)
                        except Exception:
                            pass
                return True
        if salvage_path != raw_path and os.path.exists(salvage_path):
            try:
                os.remove(salvage_path)
            except Exception:
                pass
        return False

    def _upload_stream_prefix(self, u: str, base_prefix: str) -> bool:
        st = self.state[u]
        u_dir = st["dir"]
        clean_prefix = self._clean_prefix(u, base_prefix)

        with self.state_lock:
            if base_prefix in st["uploaded"] or clean_prefix in st["uploaded"]:
                return True

        raw_file = find_raw_file(base_prefix)
        mp4_orig = base_prefix + ".mp4"

        if raw_file and (not os.path.exists(mp4_orig) or not strict_verify_mp4(raw_file, mp4_orig)):
            if not remux_flv_to_mp4(raw_file, mp4_orig):
                if not (os.path.exists(mp4_orig) and strict_verify_mp4(None, mp4_orig)):
                    if os.path.exists(mp4_orig):
                        try:
                            os.remove(mp4_orig)
                        except Exception:
                            pass
                    self._salvage_raw_file(u, raw_file)
                    return False

        raw_ref = raw_file if (raw_file and os.path.exists(raw_file)) else None
        if not strict_verify_mp4(raw_ref, mp4_orig):
            if raw_ref:
                self._salvage_raw_file(u, raw_ref)
            return False

        for ext in (".mp4", ".jsonl", ".json", ".srt", ".ass"):
            src = base_prefix + ext
            dst = clean_prefix + ext
            if os.path.exists(src) and src != dst:
                os.replace(src, dst)

        mp4_path = clean_prefix + ".mp4"
        jsonl_path = clean_prefix + ".jsonl"
        json_path = clean_prefix + ".json"
        srt_path = clean_prefix + ".srt"
        ass_path = clean_prefix + ".ass"
        thumb_path = clean_prefix + "_thumbs.jpg"
        html_path = os.path.join(u_dir, "TikTok_Player.html")

        generate_sprite_sheet(mp4_path, thumb_path)

        tag = self.get_or_reuse_session_tag(u)
        events = load_and_merge_events(jsonl_path=jsonl_path, json_path=json_path, srt_path=srt_path, ass_path=ass_path)
        if events:
            write_ass(events, ass_path)

        mp4_name = os.path.basename(mp4_path)
        thumb_name = os.path.basename(thumb_path)
        local_mp4_sz = os.path.getsize(mp4_path)

        playlist = self._build_unified_playlist(tag, u_dir, mp4_name, thumb_name, events)
        build_html(playlist, html_path)

        target_guest = (self.guest_hunter.get_host_target(u) if self.guest_hunter else None) or _read_guest_meta(u_dir)
        now_iq = iraq_now_str()
        if target_guest:
            icon = ICONS.get(target_guest, "🟣")
            title_str = f"{icon} بث {target_guest} (قست عند @{u}) ({now_iq})"
        else:
            icon = ICONS.get(u, "🟣")
            title_str = f"{icon} بث {u} ({now_iq})"

        c_badge = self.guest_hunter.get_cookie_badge() if self.guest_hunter else "⚪ غير مضبوطة"
        scans = self.guest_hunter.stats["valid_scans"] if self.guest_hunter else 0
        uid_txt = "نعم" if (self.guest_hunter and self.guest_hunter.stats["uid_resolved"]) else "لا"
        feed_note = " | ⚠️ feed محجوب 403 من IP السحابة" if (self.guest_hunter and self.guest_hunter.stats.get("feed_blocked")) else ""
        notes_str = (
            f"بث الحساب: `{u}` | توقيت العراق (UTC+3): `{now_iq}`\n"
            f"- 🛡️ **بوابة فحص الفيديو (ffprobe ≥90% مدة / ≥70% حجم):** تم الاجتياز\n"
            f"- 🔑 **حالة صلاحية `TIKTOK_COOKIES`:** {c_badge} (جولات صالحة: `{scans}` | مطابقة `user_id`: `{uid_txt}`{feed_note})"
        )

        if not ensure_release(tag, title_str, notes_str):
            return False
        self.session_tags[u] = (tag, time.time())

        mp4_ok = verify_remote_asset(tag, mp4_name, local_mp4_sz)
        if not mp4_ok:
            mp4_ok = upload_asset_with_retry(tag, mp4_path, verify_size=True, retries=3)
        if not mp4_ok:
            return False

        all_sidecars_ok = True
        for side_f in (jsonl_path, json_path, srt_path, ass_path, thumb_path, html_path):
            if os.path.exists(side_f) and os.path.getsize(side_f) > 0:
                if not upload_asset_with_retry(tag, side_f, verify_size=True, retries=3):
                    all_sidecars_ok = False

        if not all_sidecars_ok:
            return False

        with self.state_lock:
            st["uploaded"].add(base_prefix)
            st["uploaded"].add(clean_prefix)
            st["part_count"] = st.get("part_count", 0) + 1

        for p in (mp4_path, raw_file, jsonl_path, json_path, srt_path, ass_path, thumb_path, html_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
        return True

    def upload_stream_prefix(self, u: str, base_prefix: str) -> bool:
        clean_prefix = self._clean_prefix(u, base_prefix)
        try:
            with self.upload_lock:
                return self._upload_stream_prefix(u, base_prefix)
        except Exception:
            traceback.print_exc()
            return False
        finally:
            with self.state_lock:
                st = self.state.get(u)
                if st:
                    st["uploading"].discard(base_prefix)
                    st["uploading"].discard(clean_prefix)

    def async_upload_stream(self, u: str, base_prefix: str) -> None:
        with self.state_lock:
            st = self.state.get(u)
            if not st:
                return
            clean_prefix = self._clean_prefix(u, base_prefix)
            if (
                base_prefix in st["uploaded"]
                or clean_prefix in st["uploaded"]
                or base_prefix in st["uploading"]
                or clean_prefix in st["uploading"]
            ):
                return
            st["uploading"].add(base_prefix)
            st["uploading"].add(clean_prefix)

        t = threading.Thread(
            target=self.upload_stream_prefix,
            args=(u, base_prefix),
            daemon=False,
            name=f"upload-{u}",
        )
        with self.state_lock:
            self.upload_threads.append(t)
        t.start()

    def join_all(self, timeout_per_thread: int = 600) -> None:
        with self.state_lock:
            threads = list(self.upload_threads)
        for t in threads:
            if t.is_alive():
                t.join(timeout=timeout_per_thread)
