import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

from recorder.config import REPO
from recorder.media import (
    MIN_VALID_THUMB_BYTES,
    extract_audio_m4a,
    generate_sprite_sheet,
    remux_and_split_if_needed,
)
from recorder.player_builder import build_html, load_and_merge_events


def run_gh(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)


def parse_tag_list(raw: str) -> list[str]:
    out: list[str] = []
    for part in (raw or "").split(","):
        tag = part.strip()
        if tag and tag not in out:
            out.append(tag)
    return out


def delete_exact_releases(tags: list[str]) -> None:
    if not tags:
        print("[cleanup] No delete_tags specified; skipping deletions.", flush=True)
        return
    deleted = 0
    for tag in tags:
        d = run_gh(["release", "delete", tag, "--cleanup-tag", "--yes"], timeout=60)
        if d.returncode == 0:
            deleted += 1
            print(f"[cleanup] Deleted release & tag: {tag}", flush=True)
        else:
            print(f"[cleanup] Warning deleting {tag}: {d.stderr.strip()}", flush=True)
    print(f"[cleanup] Deleted {deleted}/{len(tags)} specified releases.", flush=True)


def _repair_misnamed_time_only_assets(tag: str, asset_map: dict[str, int], work_dir: str) -> bool:
    """Repair any date-stripped stream_HH-MM-SS assets (e.g. stream_00-46-13 -> stream_2026.12.09_00-46-13)."""
    known_fixes = {
        "v-f_oody7-1796772811": {
            "stream_00-46-13.mp4": "stream_2026.12.09_00-46-13.mp4",
            "stream_00-46-13_audio.m4a": "stream_2026.12.09_00-46-13_audio.m4a",
            "stream_00-46-13_thumbs.jpg": "stream_2026.12.09_00-46-13_thumbs.jpg",
        }
    }
    rename_map = known_fixes.get(tag) or {}
    changed = False
    for old_name, new_name in rename_map.items():
        if old_name not in asset_map:
            continue
        if new_name in asset_map and asset_map[new_name] >= int(asset_map[old_name] * 0.98):
            del_r = run_gh(["release", "delete-asset", tag, old_name, "--yes"], timeout=60)
            print(f"[repair:{tag}] Target {new_name} already present; removed duplicate {old_name} (rc={del_r.returncode}).", flush=True)
            changed = True
            continue
        dl = subprocess.run(
            ["gh", "release", "download", tag, "-p", old_name, "-D", work_dir, "--clobber"],
            check=False,
            timeout=600,
        )
        old_local = os.path.join(work_dir, old_name)
        new_local = os.path.join(work_dir, new_name)
        if dl.returncode != 0 or not os.path.exists(old_local):
            print(f"[repair:{tag}] Failed downloading {old_name}.", flush=True)
            continue
        os.replace(old_local, new_local)
        up = run_gh(["release", "upload", tag, new_local, "--clobber"], timeout=600)
        try:
            os.remove(new_local)
        except Exception:
            pass
        if up.returncode == 0:
            del_r = run_gh(["release", "delete-asset", tag, old_name, "--yes"], timeout=60)
            print(f"[repair:{tag}] Renamed {old_name} -> {new_name} (delete old rc={del_r.returncode}).", flush=True)
            changed = True
        else:
            print(f"[repair:{tag}] Upload failed for {new_name}: {up.stderr.strip()}", flush=True)
    return changed


def _rescue_raw_backups_in_release(tag: str, asset_map: dict[str, int], work_dir: str) -> bool:
    """Convert any salvage *_RAW_BACKUP.(flv|ts) assets into proper stream_*.mp4 + audio + thumbs."""
    raw_backups = sorted(
        n for n in asset_map
        if n.endswith("_RAW_BACKUP.flv") or n.endswith("_RAW_BACKUP.ts")
    )
    if not raw_backups:
        return False
    changed = False
    for rname in raw_backups:
        stem = re.sub(r"_RAW_BACKUP\.(flv|ts)$", "", rname)
        # Preserve YYYY.MM.DD_HH-MM-SS date prefix using non-greedy user match
        m_dated = re.match(r"^TK_(.+?)_(\d{4}\.\d{2}\.\d{2}_\d{2}-\d{2}-\d{2}.*)$", stem)
        if m_dated:
            clean_stem = "stream_" + m_dated.group(2)
        else:
            clean_stem = re.sub(r"^TK_[^_]+_", "stream_", stem)
        if not clean_stem.startswith("stream_"):
            clean_stem = "stream_" + clean_stem
        target_mp4_name = clean_stem + ".mp4"
        if target_mp4_name in asset_map:
            print(f"[rescue:{tag}] {target_mp4_name} already exists; skipping {rname}.", flush=True)
            continue
        print(f"[rescue:{tag}] Downloading {rname} for FastStart MP4 recovery...", flush=True)
        dl = subprocess.run(
            ["gh", "release", "download", tag, "-p", rname, "-D", work_dir, "--clobber"],
            check=False,
            timeout=600,
        )
        raw_local = os.path.join(work_dir, rname)
        if dl.returncode != 0 or not os.path.exists(raw_local):
            print(f"[rescue:{tag}] Failed downloading {rname}.", flush=True)
            continue
        clean_prefix = os.path.join(work_dir, clean_stem)
        segs = remux_and_split_if_needed(raw_local, clean_prefix)
        if not segs:
            print(f"[rescue:{tag}] Remux failed for {rname}; keeping raw backup untouched.", flush=True)
            try:
                os.remove(raw_local)
            except Exception:
                pass
            continue
        all_ok = True
        for seg in segs:
            seg_mp4 = seg["mp4"]
            seg_base = seg_mp4[:-4]
            seg_thumb = seg_base + "_thumbs.jpg"
            seg_audio = seg_base + "_audio.m4a"
            up_v = run_gh(["release", "upload", tag, seg_mp4, "--clobber"], timeout=600)
            if up_v.returncode != 0:
                all_ok = False
                print(f"[rescue:{tag}] Upload failed for {os.path.basename(seg_mp4)}: {up_v.stderr.strip()}", flush=True)
                break
            if extract_audio_m4a(seg_mp4, seg_audio):
                run_gh(["release", "upload", tag, seg_audio, "--clobber"], timeout=300)
            if generate_sprite_sheet(seg_mp4, seg_thumb):
                run_gh(["release", "upload", tag, seg_thumb, "--clobber"], timeout=120)
            for f in (seg_mp4, seg_audio, seg_thumb):
                if os.path.exists(f):
                    try:
                        os.remove(f)
                    except Exception:
                        pass
        try:
            os.remove(raw_local)
        except Exception:
            pass
        if all_ok:
            del_raw = run_gh(["release", "delete-asset", tag, rname, "--yes"], timeout=60)
            print(
                f"[rescue:{tag}] Recovered {rname} -> {len(segs)} MP4 part(s); "
                f"removed raw backup (rc={del_raw.returncode}).",
                flush=True,
            )
            changed = True
    return changed


def rebuild_release_player(tag: str) -> None:
    vr = run_gh(["release", "view", tag, "--json", "assets"], timeout=60)
    if vr.returncode != 0 or not vr.stdout.strip():
        print(f"[rebuild] Release {tag} not found; skipping rebuild.", flush=True)
        return
    assets = json.loads(vr.stdout).get("assets") or []
    asset_map = {a["name"]: int(a.get("size") or 0) for a in assets if a.get("name")}

    work_dir = tempfile.mkdtemp(prefix=f"rebuild_{tag}_")
    try:
        repaired = _repair_misnamed_time_only_assets(tag, asset_map, work_dir)
        rescued = _rescue_raw_backups_in_release(tag, asset_map, work_dir)
        if repaired or rescued:
            vr2 = run_gh(["release", "view", tag, "--json", "assets"], timeout=60)
            if vr2.returncode == 0 and vr2.stdout.strip():
                assets = json.loads(vr2.stdout).get("assets") or []
                asset_map = {a["name"]: int(a.get("size") or 0) for a in assets if a.get("name")}

        mp4_names = sorted([
            n for n in asset_map
            if n.endswith(".mp4") and not n.startswith("LIVE_PREVIEW_") and not n.endswith("_sd.mp4")
        ])
        if not mp4_names:
            print(f"[rebuild] No MP4 assets in {tag}.", flush=True)
            return

        parts = []
        for idx, mname in enumerate(mp4_names):
            bname = mname[:-4]
            t_name = bname + "_thumbs.jpg"
            sd_name = bname + "_sd.mp4"
            au_name = bname + "_audio.m4a"
            thumb_sz = asset_map.get(t_name, 0)
            has_good_thumb = thumb_sz >= MIN_VALID_THUMB_BYTES

            if not has_good_thumb:
                print(f"[rebuild:{tag}] Generating missing/empty sprite for {mname}...", flush=True)
                dl = subprocess.run(
                    ["gh", "release", "download", tag, "-p", mname, "-D", work_dir, "--clobber"],
                    check=False,
                    timeout=600,
                )
                mp4_local = os.path.join(work_dir, mname)
                thumb_local = os.path.join(work_dir, t_name)
                if dl.returncode == 0 and os.path.exists(mp4_local):
                    if generate_sprite_sheet(mp4_local, thumb_local):
                        up = run_gh(["release", "upload", tag, thumb_local, "--clobber"], timeout=120)
                        if up.returncode == 0:
                            has_good_thumb = True
                            print(f"[rebuild:{tag}] Uploaded {t_name} ({os.path.getsize(thumb_local)} bytes)", flush=True)
                    try:
                        os.remove(mp4_local)
                    except Exception:
                        pass

            jl_name, j_name, s_name = bname + ".jsonl", bname + ".json", bname + ".srt"
            for fn in (jl_name, j_name, s_name):
                if fn in asset_map:
                    subprocess.run(
                        ["gh", "release", "download", tag, "-p", fn, "-D", work_dir, "--clobber"],
                        check=False,
                        timeout=120,
                    )
            evs = load_and_merge_events(
                jsonl_path=os.path.join(work_dir, jl_name),
                json_path=os.path.join(work_dir, j_name),
                srt_path=os.path.join(work_dir, s_name),
            )
            parts.append({
                "part": idx + 1,
                "video_url": f"https://github.com/{REPO}/releases/download/{tag}/{mname}",
                "thumb_url": f"https://github.com/{REPO}/releases/download/{tag}/{t_name}" if has_good_thumb else "",
                "sd_url": f"https://github.com/{REPO}/releases/download/{tag}/{sd_name}" if sd_name in asset_map else "",
                "audio_url": f"https://github.com/{REPO}/releases/download/{tag}/{au_name}" if au_name in asset_map else "",
                "events": evs,
            })

        html_out = os.path.join(work_dir, "TikTok_Player.html")
        html_size = build_html(parts, html_out)
        print(f"[rebuild:{tag}] Built TikTok_Player.html: {html_size} bytes ({html_size / 1024:.1f} KB)", flush=True)
        up_html = run_gh(["release", "upload", tag, html_out, "--clobber"], timeout=120)
        if up_html.returncode != 0:
            print(f"[rebuild:{tag}] Failed uploading TikTok_Player.html: {up_html.stderr}", flush=True)
            sys.exit(1)
        print(f"[rebuild:{tag}] Uploaded TikTok_Player.html successfully.", flush=True)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main() -> None:
    delete_tags = parse_tag_list(os.environ.get("DELETE_TAGS", ""))
    rebuild_tags = parse_tag_list(os.environ.get("REBUILD_TAGS", ""))
    delete_exact_releases(delete_tags)
    for tag in rebuild_tags:
        rebuild_release_player(tag)


if __name__ == "__main__":
    main()
