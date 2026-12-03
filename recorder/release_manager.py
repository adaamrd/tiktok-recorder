import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone

from recorder.config import (
    ICONS,
    REPO,
    SESSION_WINDOW_SEC,
    iraq_now_str,
)
from recorder.media import generate_sprite_sheet, remux_flv_to_mp4, strict_verify_mp4
from recorder.player_builder import build_unified_html, load_and_merge_events, write_ass


def _parse_iso_ts(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def get_release_assets(tag: str) -> list[dict]:
    try:
        r = subprocess.run(
            ["gh", "release", "view", tag, "--json", "assets,publishedAt"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return []
        return json.loads(r.stdout).get("assets") or []
    except Exception:
        return []


def verify_remote_asset(tag: str, asset_name: str, expected_local_size: int, min_ratio: float = 0.98) -> bool:
    assets = get_release_assets(tag)
    for a in assets:
        if a.get("name") == asset_name:
            r_sz = int(a.get("size") or 0)
            r_st = a.get("state", "uploaded")
            if r_st == "uploaded" and r_sz >= int(expected_local_size * min_ratio) and r_sz > 0:
                return True
    return False


def get_or_reuse_session_tag(u: str, session_tags: dict, max_age_sec: int = SESSION_WINDOW_SEC) -> str:
    """Reuse active Release within an 8-hour window based on latest asset updatedAt (not tag creation time)."""
    if u in session_tags:
        return session_tags[u]
    prefix = f"v-{u}-"
    now = time.time()
    try:
        r = subprocess.run(
            ["gh", "release", "list", "--limit", "15", "--json", "tagName,publishedAt"],
            capture_output=True,
            text=True,
            timeout=30,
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
                    timeout=30,
                )
                if vr.returncode != 0 or not vr.stdout.strip():
                    continue
                info = json.loads(vr.stdout)
                assets = info.get("assets") or []
                if not any(a.get("name", "").endswith(".mp4") for a in assets):
                    continue
                latest_ts = _parse_iso_ts(info.get("publishedAt"))
                for a in assets:
                    ts = _parse_iso_ts(a.get("updatedAt") or a.get("createdAt"))
                    if ts > latest_ts:
                        latest_ts = ts
                if latest_ts > 0 and (now - latest_ts) <= max_age_sec:
                    session_tags[u] = tag
                    return tag
                break
    except Exception:
        pass
    tag = f"v-{u}-{int(now)}"
    session_tags[u] = tag
    return tag


def ensure_release(tag: str, title_str: str, notes_str: str) -> bool:
    vr = subprocess.run(["gh", "release", "view", tag], capture_output=True, text=True, timeout=30)
    if vr.returncode == 0:
        return True
    cr = subprocess.run(
        ["gh", "release", "create", tag, "--latest", "--title", title_str, "--notes", notes_str],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return cr.returncode == 0


def upload_asset_with_retry(tag: str, filepath: str, verify_min_ratio: float = 0.98, retries: int = 3) -> bool:
    if not filepath or not os.path.exists(filepath) or os.path.getsize(filepath) <= 0:
        return False
    fname = os.path.basename(filepath)
    fsize = os.path.getsize(filepath)
    if verify_remote_asset(tag, fname, fsize, min_ratio=verify_min_ratio):
        return True
    for attempt in range(1, retries + 1):
        up = subprocess.run(
            ["gh", "release", "upload", tag, filepath, "--clobber"],
            capture_output=True,
            text=True,
            timeout=1800,
        )
        if up.returncode == 0:
            if verify_remote_asset(tag, fname, fsize, min_ratio=verify_min_ratio):
                return True
        time.sleep(4 * attempt)
    return False


def build_release_playlist_parts(
    tag: str,
    u_dir: str,
    current_mp4_name: str,
    current_thumb_name: str,
    current_events: list[dict],
) -> list[dict]:
    assets = get_release_assets(tag)
    asset_names = {a.get("name", "") for a in assets}
    mp4_names = sorted(list({n for n in asset_names if n.endswith(".mp4")} | {current_mp4_name}))
    pl_dir = os.path.join(u_dir, "pl_tmp")
    shutil.rmtree(pl_dir, ignore_errors=True)
    os.makedirs(pl_dir, exist_ok=True)
    parts: list[dict] = []
    try:
        for idx, mname in enumerate(mp4_names):
            bname = mname[:-4]
            v_url = f"https://github.com/{REPO}/releases/download/{tag}/{mname}"
            t_name = bname + "_thumbs.jpg"
            has_t = (
                (mname == current_mp4_name and os.path.exists(os.path.join(u_dir, current_thumb_name)))
                or (t_name in asset_names)
            )
            t_url = f"https://github.com/{REPO}/releases/download/{tag}/{t_name}" if has_t else ""
            if mname == current_mp4_name:
                evs = current_events
            else:
                evs = []
                for ext in (".jsonl", ".json", ".srt"):
                    cand = bname + ext
                    if cand in asset_names:
                        subprocess.run(
                            ["gh", "release", "download", tag, "-p", cand, "-D", pl_dir, "--clobber"],
                            check=False,
                            timeout=60,
                        )
                jp_l = os.path.join(pl_dir, bname + ".jsonl")
                jp = os.path.join(pl_dir, bname + ".json")
                sp = os.path.join(pl_dir, bname + ".srt")
                evs = load_and_merge_events(
                    jsonl_path=jp_l if os.path.exists(jp_l) else None,
                    json_path=jp if os.path.exists(jp) else None,
                    srt_path=sp if os.path.exists(sp) else None,
                )
            parts.append({
                "part": idx + 1,
                "video_url": v_url,
                "thumb_url": t_url,
                "events": evs,
            })
    finally:
        shutil.rmtree(pl_dir, ignore_errors=True)
    return parts


def salvage_raw_flv(u: str, raw_flv: str, st: dict, session_tags: dict, state_lock) -> bool:
    if not raw_flv or not os.path.exists(raw_flv) or os.path.getsize(raw_flv) < 500_000:
        return False
    tag = get_or_reuse_session_tag(u, session_tags)
    title_str = f"⚠️ نسخة خام احتياطية {u} ({iraq_now_str()})"
    notes_str = f"ملف البث الخام الأصلي لحساب `{u}` (تم رفعه تلقائياً بعد فشل بوابة التحويل لحمايته من الضياع)."
    if not ensure_release(tag, title_str, notes_str):
        return False
    salvage_path = raw_flv.replace("_flv.mp4", "_RAW_BACKUP.flv")
    try:
        shutil.copyfile(raw_flv, salvage_path)
    except Exception:
        salvage_path = raw_flv
    try:
        if not upload_asset_with_retry(tag, salvage_path, verify_min_ratio=0.98, retries=3):
            return False
        base_p = raw_flv[:-8]
        side_ok = True
        side_files = []
        for ext in (".jsonl", ".json", ".srt", ".ass"):
            sf = base_p + ext
            if os.path.exists(sf) and os.path.getsize(sf) > 0:
                side_files.append(sf)
                if not upload_asset_with_retry(tag, sf, verify_min_ratio=0.98, retries=3):
                    side_ok = False
        if not side_ok:
            return False
        with state_lock:
            st["uploaded"].add(base_p)
        for p in [salvage_path, raw_flv, raw_flv + ".ready"] + side_files:
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
        return True
    finally:
        if salvage_path != raw_flv and os.path.exists(salvage_path):
            try:
                os.remove(salvage_path)
            except Exception:
                pass


def upload_stream_prefix(
    u: str,
    base_prefix: str,
    st: dict,
    session_tags: dict,
    guest_host_label: dict,
    radar_stats: dict,
    state_lock,
    upload_lock,
) -> bool:
    u_dir = st["dir"]
    clean_base = os.path.basename(base_prefix).replace(f"TK_{u}_", "stream_").replace(u, "stream")
    clean_prefix = os.path.join(u_dir, clean_base)

    with state_lock:
        if base_prefix in st["uploaded"] or clean_prefix in st["uploaded"]:
            return True

    raw_flv = base_prefix + "_flv.mp4"
    mp4_orig = base_prefix + ".mp4"

    # Single-pass atomic remux (runs outside upload_lock so CPU/disk work doesn't block other metadata)
    if os.path.exists(raw_flv) and (not os.path.exists(mp4_orig) or not strict_verify_mp4(raw_flv, mp4_orig)):
        if not remux_flv_to_mp4(raw_flv, mp4_orig):
            if not (os.path.exists(mp4_orig) and strict_verify_mp4(None, mp4_orig)):
                if os.path.exists(mp4_orig):
                    try:
                        os.remove(mp4_orig)
                    except Exception:
                        pass
                with upload_lock:
                    return salvage_raw_flv(u, raw_flv, st, session_tags, state_lock)

    raw_ref = raw_flv if os.path.exists(raw_flv) else None
    if not strict_verify_mp4(raw_ref, mp4_orig):
        if os.path.exists(raw_flv):
            with upload_lock:
                return salvage_raw_flv(u, raw_flv, st, session_tags, state_lock)
        return False

    for ext in (".mp4", ".srt", ".jsonl", ".json", ".ass"):
        src = base_prefix + ext
        dst = clean_prefix + ext
        if os.path.exists(src) and src != dst:
            os.replace(src, dst)

    mp4_path = clean_prefix + ".mp4"
    srt_path = clean_prefix + ".srt"
    jsonl_path = clean_prefix + ".jsonl"
    json_path = clean_prefix + ".json"
    ass_path = clean_prefix + ".ass"
    thumb_path = clean_prefix + "_thumbs.jpg"
    html_path = os.path.join(u_dir, "TikTok_Player.html")

    generate_sprite_sheet(mp4_path, thumb_path)
    events = load_and_merge_events(
        jsonl_path=jsonl_path if os.path.exists(jsonl_path) else None,
        json_path=json_path if os.path.exists(json_path) else None,
        srt_path=srt_path if os.path.exists(srt_path) else None,
        ass_path=ass_path if os.path.exists(ass_path) else None,
    )
    if events:
        write_ass(events, ass_path)

    mp4_name = os.path.basename(mp4_path)
    thumb_name = os.path.basename(thumb_path)

    with upload_lock:
        tag = get_or_reuse_session_tag(u, session_tags, max_age_sec=SESSION_WINDOW_SEC)
        target_guest = guest_host_label.get(u)
        if target_guest:
            icon = ICONS.get(target_guest, "🟣")
            title_str = f"{icon} بث {target_guest} (قست عند @{u}) ({iraq_now_str()})"
        else:
            icon = ICONS.get(u, "🟣")
            title_str = f"{icon} بث {u} ({iraq_now_str()})"

        if not radar_stats.get("cookie_checked"):
            c_badge = "🟡 لم يُفحص بعد"
        elif radar_stats.get("cookie_ok"):
            c_badge = "🟢 صالحة ومفعّلة"
        else:
            c_badge = f"🔴 منتهية أو غير صالحة ({radar_stats.get('last_err') or 'unauthorized'})"

        uid_str = radar_stats.get("target_uid") or "غير محلول"
        notes_str = (
            f"بث الحساب: `{u}` | التوقيت (العراق UTC+3): `{iraq_now_str()}`\n"
            f"- 🛡️ **بوابة فحص الفيديو (ffprobe Duration >= 90% + Size >= 70%):** تم الاجتياز\n"
            f"- 🔑 **حالة كوكيز الرادار (`TIKTOK_COOKIES`):** {c_badge}\n"
            f"- 📡 **إحصائيات الرادار:** جولات ناجحة `{radar_stats.get('valid_scans', 0)}` / `{radar_stats.get('scans', 0)}` | معرّف `f_oody7`: `{uid_str}` | دائرة المضيفين: `{radar_stats.get('circle_size', 0)}`"
        )

        if not ensure_release(tag, title_str, notes_str):
            return False

        # Upload video first (skips automatically if already verified on Release)
        if not upload_asset_with_retry(tag, mp4_path, verify_min_ratio=0.98, retries=3):
            return False

        # Upload sidecars & verify >=98%
        meta_ok = True
        sidecar_paths = [p for p in (jsonl_path, json_path, srt_path, ass_path, thumb_path) if os.path.exists(p) and os.path.getsize(p) > 0]
        for sf in sidecar_paths:
            if not upload_asset_with_retry(tag, sf, verify_min_ratio=0.98, retries=3):
                meta_ok = False

        # Build and upload unified compressed TikTok_Player.html (<600 KB)
        parts = build_release_playlist_parts(tag, u_dir, mp4_name, thumb_name, events)
        player_sz = build_unified_html(parts, html_path)
        print(f"[player] Built unified TikTok_Player.html ({player_sz / 1024:.1f} KB, {len(parts)} parts)")
        player_ok = upload_asset_with_retry(tag, html_path, verify_min_ratio=0.98, retries=3)

        if not (meta_ok and player_ok):
            return False

        with state_lock:
            st["uploaded"].add(base_prefix)
            st["uploaded"].add(clean_prefix)

        # Clean up ALL local files for this verified part
        cleanup_targets = [
            mp4_path,
            raw_flv,
            raw_flv + ".ready",
            jsonl_path,
            json_path,
            srt_path,
            ass_path,
            thumb_path,
        ]
        for p in cleanup_targets:
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
        return True
