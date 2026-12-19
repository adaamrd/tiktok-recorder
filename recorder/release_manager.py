import glob
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from datetime import datetime

from recorder.config import (
    ICONS,
    MIN_FREE_DISK_BYTES,
    MIN_VIDEO_BYTES,
    MULTI_STREAM_PREVIEW_MIN_FREE_BYTES,
    OUT_DIR,
    PREVIEW_MIN_FREE_DISK_BYTES,
    REMOTE_VERIFY_RATIO,
    REPO,
    SESSION_WINDOW_SEC,
    iraq_now_str,
)
from recorder.media import (
    extract_audio_m4a,
    ffprobe_info,
    find_raw_file,
    generate_sprite_sheet,
    get_free_disk_bytes,
    remux_and_split_if_needed,
    remux_preview_snapshot,
    remux_sd_segment,
    strict_verify_mp4,
    strip_raw_suffix,
)
from recorder.player_builder import (
    build_html,
    load_and_merge_events,
    slice_events_for_segment,
    write_ass,
    write_jsonl,
    write_srt,
)

PREVIEW_ASSET_NAMES = (
    "LIVE_PREVIEW_A.mp4",
    "LIVE_PREVIEW_B.mp4",
    "LIVE_PREVIEW_A_audio.m4a",
    "LIVE_PREVIEW_B_audio.m4a",
    "LIVE_PREVIEW_A_thumbs.jpg",
    "LIVE_PREVIEW_B_thumbs.jpg",
    "LIVE_PREVIEW_Player.html",
)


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


def _read_sd_offset(base_prefix: str) -> float:
    meta_p = base_prefix + ".sd_meta.json"
    if not os.path.exists(meta_p):
        return 0.0
    try:
        with open(meta_p, "r", encoding="utf-8") as f:
            return max(0.0, float((json.load(f) or {}).get("sd_offset") or 0.0))
    except Exception:
        return 0.0


def _is_primary_mp4_name(name: str) -> bool:
    return (
        bool(name)
        and name.endswith(".mp4")
        and not name.startswith("LIVE_PREVIEW_")
        and not name.endswith("_sd.mp4")
    )


def _reclaim_nonessential_sd_space(target_bytes: int, preferred_sd_raw: str | None = None) -> None:
    """Drop non-essential .sd_raw sidecar files if disk space is tight before remuxing Origin."""
    if get_free_disk_bytes(OUT_DIR) >= target_bytes:
        return
    candidates: list[str] = []
    if preferred_sd_raw and os.path.exists(preferred_sd_raw):
        candidates.append(preferred_sd_raw)
    if os.path.isdir(OUT_DIR):
        for entry in os.listdir(OUT_DIR):
            sub = os.path.join(OUT_DIR, entry)
            if not os.path.isdir(sub):
                continue
            for p in glob.glob(os.path.join(sub, "*.sd_raw")):
                if p not in candidates and os.path.exists(p):
                    candidates.append(p)
    for p in candidates:
        if get_free_disk_bytes(OUT_DIR) >= target_bytes:
            break
        try:
            sz_mb = os.path.getsize(p) / 1e6
            os.remove(p)
            print(f"[disk-rescue] Removed non-essential SD sidecar ({sz_mb:.1f} MB) to protect Origin remux.", flush=True)
        except Exception:
            pass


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
            ["gh", "release", "edit", tag, "--title", title_str, "--notes", notes_str],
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


def cleanup_preview_assets_remote(tag: str) -> None:
    try:
        vr = subprocess.run(["gh", "release", "view", tag, "--json", "assets"], capture_output=True, text=True, timeout=25)
        if vr.returncode != 0 or not vr.stdout.strip():
            return
        names = {a.get("name", "") for a in (json.loads(vr.stdout).get("assets") or [])}
        for pname in PREVIEW_ASSET_NAMES:
            if pname in names:
                subprocess.run(
                    ["gh", "release", "delete-asset", tag, pname, "--yes"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
    except Exception:
        pass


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

    def _build_title_and_notes(self, u: str, u_dir: str, is_preview: bool = False) -> tuple[str, str]:
        target_guest = (self.guest_hunter.get_host_target(u) if self.guest_hunter else None) or _read_guest_meta(u_dir)
        now_iq = iraq_now_str()
        prefix_icon = "🔴 معاينة حية " if is_preview else ""
        if target_guest:
            icon = ICONS.get(target_guest, "🟣")
            title_str = f"{icon} {prefix_icon}بث {target_guest} (قست عند @{u}) ({now_iq})"
        else:
            icon = ICONS.get(u, "🟣")
            title_str = f"{icon} {prefix_icon}بث {u} ({now_iq})"

        c_badge = self.guest_hunter.get_cookie_badge() if self.guest_hunter else "⚪ غير مضبوطة"
        scans = self.guest_hunter.stats["valid_scans"] if self.guest_hunter else 0
        uid_txt = "نعم" if (self.guest_hunter and self.guest_hunter.stats["uid_resolved"]) else "لا"
        feed_note = " | ⚠️ feed محجوب 403 من IP السحابة" if (self.guest_hunter and self.guest_hunter.stats.get("feed_blocked")) else ""
        mode_line = (
            "- 🔴 **الحالة:** البث ما زال يُسجّل — استخدم `LIVE_PREVIEW_Player.html` للمعاينة الفورية بدون تقطيع\n"
            if is_preview
            else "- 🛡️ **بوابة الفحص والجودة (ffprobe + قص صفري على Keyframe + جودات Origin/SD/Audio):** تم الاجتياز\n"
        )
        notes_str = (
            f"بث الحساب: `{u}` | توقيت العراق (UTC+3): `{now_iq}`\n"
            f"{mode_line}"
            f"- 🔑 **حالة صلاحية `TIKTOK_COOKIES`:** {c_badge} (جولات صالحة: `{scans}` | مطابقة `user_id`: `{uid_txt}`{feed_note})"
        )
        return title_str, notes_str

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
        local_parts: dict[str, dict],
    ) -> list[dict]:
        """Build unified playlist of all primary stream_*.mp4 assets with optional SD & Audio tracks."""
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
        mp4_names = sorted(
            {n for n in asset_names if _is_primary_mp4_name(n)}
            | set(local_parts.keys())
        )

        pl_dir = os.path.join(u_dir, "pl_tmp")
        shutil.rmtree(pl_dir, ignore_errors=True)
        os.makedirs(pl_dir, exist_ok=True)

        parts: list[dict] = []
        try:
            for idx, mname in enumerate(mp4_names):
                bname = mname[:-4]
                v_url = f"https://github.com/{REPO}/releases/download/{tag}/{mname}"
                t_name = bname + "_thumbs.jpg"
                sd_name = bname + "_sd.mp4"
                au_name = bname + "_audio.m4a"
                if mname in local_parts:
                    lp = local_parts[mname]
                    has_thumb = bool(lp.get("has_thumb")) or (t_name in asset_names)
                    has_sd = bool(lp.get("has_sd")) or (sd_name in asset_names)
                    has_au = bool(lp.get("has_audio")) or (au_name in asset_names)
                    evs = lp.get("events") or []
                else:
                    has_thumb = t_name in asset_names
                    has_sd = sd_name in asset_names
                    has_au = au_name in asset_names
                    jl_name = bname + ".jsonl"
                    j_name = bname + ".json"
                    s_name = bname + ".srt"
                    for dn in (n for n in (jl_name, j_name, s_name) if n in asset_names):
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
                t_url = f"https://github.com/{REPO}/releases/download/{tag}/{t_name}" if has_thumb else ""
                sd_url = f"https://github.com/{REPO}/releases/download/{tag}/{sd_name}" if has_sd else ""
                au_url = f"https://github.com/{REPO}/releases/download/{tag}/{au_name}" if has_au else ""
                parts.append({
                    "part": idx + 1,
                    "video_url": v_url,
                    "thumb_url": t_url,
                    "sd_url": sd_url,
                    "audio_url": au_url,
                    "events": evs,
                })
        finally:
            shutil.rmtree(pl_dir, ignore_errors=True)
        return parts

    def upload_live_preview(self, u: str, active_raw: str, reason: str = "auto") -> bool:
        """Create and upload a non-disruptive A/B rotated LIVE_PREVIEW snapshot while recording continues."""
        min_disk = MULTI_STREAM_PREVIEW_MIN_FREE_BYTES if reason.startswith("auto") else PREVIEW_MIN_FREE_DISK_BYTES
        if get_free_disk_bytes(OUT_DIR) < min_disk:
            print(f"[preview:{u}] Skipped ({reason}): free disk < {min_disk/1e9:.1f} GB safety floor.", flush=True)
            return False

        with self.state_lock:
            st = self.state.get(u)
            if not st:
                return False
            u_dir = st["dir"]
            slot = st.get("preview_slot", "A")
            jsonl_src = st.get("jsonl")
            srt_src = st.get("srt")

        work_dir = tempfile.mkdtemp(prefix=f"preview_{u}_")
        try:
            mp4_name = f"LIVE_PREVIEW_{slot}.mp4"
            au_name = f"LIVE_PREVIEW_{slot}_audio.m4a"
            thumb_name = f"LIVE_PREVIEW_{slot}_thumbs.jpg"
            mp4_out = os.path.join(work_dir, mp4_name)
            au_out = os.path.join(work_dir, au_name)
            thumb_out = os.path.join(work_dir, thumb_name)
            html_out = os.path.join(work_dir, "LIVE_PREVIEW_Player.html")

            ok_remux, chat_offset = remux_preview_snapshot(active_raw, work_dir, mp4_out)
            if not ok_remux:
                return False

            jl_copy = os.path.join(work_dir, "chat.jsonl")
            srt_copy = os.path.join(work_dir, "chat.srt")
            if jsonl_src and os.path.exists(jsonl_src):
                try:
                    shutil.copyfile(jsonl_src, jl_copy)
                except Exception:
                    pass
            if srt_src and os.path.exists(srt_src):
                try:
                    shutil.copyfile(srt_src, srt_copy)
                except Exception:
                    pass
            events = load_and_merge_events(jsonl_path=jl_copy, srt_path=srt_copy)
            if chat_offset > 0:
                events = slice_events_for_segment(events, chat_offset, None, is_last=True)

            has_thumb = generate_sprite_sheet(mp4_out, thumb_out, timeout=75)
            has_au = extract_audio_m4a(mp4_out, au_out, timeout=60)

            with self.upload_lock:
                tag = self.get_or_reuse_session_tag(u)
                title_str, notes_str = self._build_title_and_notes(u, u_dir, is_preview=True)
                if not ensure_release(tag, title_str, notes_str):
                    return False
                self.session_tags[u] = (tag, time.time())

                if not upload_asset_with_retry(tag, mp4_out, verify_size=True, retries=2):
                    return False
                if has_thumb:
                    has_thumb = upload_asset_with_retry(tag, thumb_out, verify_size=False, retries=2)
                if has_au:
                    has_au = upload_asset_with_retry(tag, au_out, verify_size=False, retries=2)

                v_url = f"https://github.com/{REPO}/releases/download/{tag}/{mp4_name}"
                t_url = f"https://github.com/{REPO}/releases/download/{tag}/{thumb_name}" if has_thumb else ""
                au_url = f"https://github.com/{REPO}/releases/download/{tag}/{au_name}" if has_au else ""
                build_html(
                    [{"part": 1, "video_url": v_url, "thumb_url": t_url, "audio_url": au_url, "events": events}],
                    html_out,
                )
                upload_asset_with_retry(tag, html_out, verify_size=True, retries=2)

            with self.state_lock:
                if u in self.state:
                    self.state[u]["preview_slot"] = "B" if slot == "A" else "A"
                    self.state[u]["last_preview_ts"] = time.time()
            print(f"[preview:{u}] Uploaded {mp4_name} + LIVE_PREVIEW_Player.html ({reason}) -> {tag}", flush=True)
            return True
        except Exception as exc:
            print(f"[preview:{u}] Failed ({reason}): {exc}", flush=True)
            return False
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            with self.state_lock:
                if u in self.state:
                    self.state[u]["preview_running"] = False

    def async_live_preview(self, u: str, active_raw: str, reason: str = "auto") -> bool:
        with self.state_lock:
            st = self.state.get(u)
            if not st or st.get("preview_running"):
                return False
            st["preview_running"] = True
        t = threading.Thread(
            target=self.upload_live_preview,
            args=(u, active_raw, reason),
            daemon=True,
            name=f"preview-{u}",
        )
        t.start()
        return True

    def _salvage_raw_file(self, u: str, raw_path: str) -> bool:
        if not raw_path or not os.path.exists(raw_path) or os.path.getsize(raw_path) < MIN_VIDEO_BYTES:
            return False
        if os.path.getsize(raw_path) > 2_000_000_000:
            print(f"[salvage:{u}] Raw file > 2 GB cannot upload directly; keeping on disk.", flush=True)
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
                for p in (salvage_path, raw_path, base_p + ".jsonl", base_p + ".json", base_p + ".srt", base_p + ".ass", base_p + ".sd_raw", base_p + ".sd_meta.json"):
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
        sd_raw = base_prefix + ".sd_raw"
        sd_meta = base_prefix + ".sd_meta.json"
        sd_offset = _read_sd_offset(base_prefix)
        segments: list[dict] = []

        if raw_file and os.path.exists(raw_file):
            raw_sz = os.path.getsize(raw_file)
            _reclaim_nonessential_sd_space(max(MIN_FREE_DISK_BYTES, int(raw_sz * 1.35)), preferred_sd_raw=sd_raw)
            segments = remux_and_split_if_needed(raw_file, clean_prefix)
            if not segments:
                if os.path.exists(mp4_orig) and strict_verify_mp4(None, mp4_orig):
                    dst_mp4 = clean_prefix + ".mp4"
                    if mp4_orig != dst_mp4:
                        os.replace(mp4_orig, dst_mp4)
                    meta = ffprobe_info(dst_mp4)
                    segments = [{"mp4": dst_mp4, "start": 0.0, "end": meta["duration"], "duration": meta["duration"]}]
                else:
                    self._salvage_raw_file(u, raw_file)
                    return False
        elif os.path.exists(mp4_orig) and strict_verify_mp4(None, mp4_orig):
            dst_mp4 = clean_prefix + ".mp4"
            if mp4_orig != dst_mp4:
                os.replace(mp4_orig, dst_mp4)
            meta = ffprobe_info(dst_mp4)
            segments = [{"mp4": dst_mp4, "start": 0.0, "end": meta["duration"], "duration": meta["duration"]}]
        else:
            return False

        has_sd_raw = os.path.exists(sd_raw) and os.path.getsize(sd_raw) >= MIN_VIDEO_BYTES

        all_events = load_and_merge_events(
            jsonl_path=base_prefix + ".jsonl" if os.path.exists(base_prefix + ".jsonl") else clean_prefix + ".jsonl",
            json_path=base_prefix + ".json" if os.path.exists(base_prefix + ".json") else clean_prefix + ".json",
            srt_path=base_prefix + ".srt" if os.path.exists(base_prefix + ".srt") else clean_prefix + ".srt",
            ass_path=base_prefix + ".ass" if os.path.exists(base_prefix + ".ass") else clean_prefix + ".ass",
        )

        tag = self.get_or_reuse_session_tag(u)
        title_str, notes_str = self._build_title_and_notes(u, u_dir, is_preview=False)
        if not ensure_release(tag, title_str, notes_str):
            return False
        self.session_tags[u] = (tag, time.time())

        local_parts: dict[str, dict] = {}
        files_to_cleanup: set[str] = {sd_raw, sd_meta}
        if raw_file:
            files_to_cleanup.add(raw_file)
        for ext in (".jsonl", ".json", ".srt", ".ass", ".mp4"):
            files_to_cleanup.add(base_prefix + ext)
            files_to_cleanup.add(clean_prefix + ext)

        total_segs = len(segments)
        for idx, seg in enumerate(segments):
            seg_mp4 = seg["mp4"]
            seg_base = seg_mp4[:-4]
            seg_mp4_name = os.path.basename(seg_mp4)
            seg_jsonl = seg_base + ".jsonl"
            seg_srt = seg_base + ".srt"
            seg_ass = seg_base + ".ass"
            seg_thumb = seg_base + "_thumbs.jpg"
            seg_sd = seg_base + "_sd.mp4"
            seg_audio = seg_base + "_audio.m4a"
            files_to_cleanup.update((seg_mp4, seg_jsonl, seg_srt, seg_ass, seg_thumb, seg_sd, seg_audio))

            seg_events = (
                all_events
                if total_segs == 1
                else slice_events_for_segment(all_events, seg["start"], seg["end"], is_last=(idx == total_segs - 1))
            )
            if seg_events:
                write_jsonl(seg_events, seg_jsonl)
                write_srt(seg_events, seg_srt)
                write_ass(seg_events, seg_ass)

            has_thumb = generate_sprite_sheet(seg_mp4, seg_thumb)
            has_audio = extract_audio_m4a(seg_mp4, seg_audio)
            has_sd = False
            if has_sd_raw and get_free_disk_bytes(OUT_DIR) >= MIN_FREE_DISK_BYTES:
                sd_start = max(0.0, seg["start"] - sd_offset)
                has_sd = remux_sd_segment(
                    sd_raw,
                    seg_sd,
                    start_sec=sd_start,
                    duration_sec=seg["duration"],
                    is_full=(total_segs == 1),
                )

            local_mp4_sz = os.path.getsize(seg_mp4)
            mp4_ok = verify_remote_asset(tag, seg_mp4_name, local_mp4_sz)
            if not mp4_ok:
                mp4_ok = upload_asset_with_retry(tag, seg_mp4, verify_size=True, retries=3)
            if not mp4_ok:
                return False

            for side_f in (seg_jsonl, seg_srt, seg_ass, seg_thumb):
                if os.path.exists(side_f) and os.path.getsize(side_f) > 0:
                    if not upload_asset_with_retry(tag, side_f, verify_size=True, retries=3):
                        return False

            sd_uploaded = False
            if has_sd and os.path.exists(seg_sd):
                sd_uploaded = upload_asset_with_retry(tag, seg_sd, verify_size=True, retries=2)
            au_uploaded = False
            if has_audio and os.path.exists(seg_audio):
                au_uploaded = upload_asset_with_retry(tag, seg_audio, verify_size=True, retries=2)

            local_parts[seg_mp4_name] = {
                "events": seg_events,
                "has_thumb": has_thumb,
                "has_sd": sd_uploaded,
                "has_audio": au_uploaded,
            }

            # Immediately reclaim verified segment disk space (crucial when 2-3 streams are live)
            for seg_done_f in (seg_mp4, seg_sd, seg_audio, seg_thumb):
                if seg_done_f and os.path.exists(seg_done_f):
                    try:
                        os.remove(seg_done_f)
                    except Exception:
                        pass

        html_path = os.path.join(u_dir, "TikTok_Player.html")
        files_to_cleanup.add(html_path)
        playlist = self._build_unified_playlist(tag, u_dir, local_parts)
        build_html(playlist, html_path)
        if not upload_asset_with_retry(tag, html_path, verify_size=True, retries=3):
            return False

        cleanup_preview_assets_remote(tag)

        with self.state_lock:
            st["uploaded"].add(base_prefix)
            st["uploaded"].add(clean_prefix)
            st["part_count"] = st.get("part_count", 0) + total_segs

        for p in files_to_cleanup:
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

    def join_all(self, timeout_per_thread: int = 900) -> None:
        with self.state_lock:
            threads = list(self.upload_threads)
        for t in threads:
            if t.is_alive():
                t.join(timeout=timeout_per_thread)
