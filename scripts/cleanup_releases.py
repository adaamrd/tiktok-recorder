"""Deletes all releases & tags except KEEP_TAG (up to 200 via gh CLI),
and rebuilds missing _thumbs.jpg and compressed TikTok_Player.html for KEEP_TAG."""

import json
import os
import shutil
import subprocess
import sys
import tempfile

from recorder.config import REPO
from recorder.media import generate_sprite_sheet
from recorder.player_builder import build_unified_html, load_and_merge_events


def run_gh(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=timeout)


def main() -> None:
    keep_tag = os.environ.get("KEEP_TAG", "v-f_oody7-1796256891").strip()
    rebuild_player = os.environ.get("REBUILD_PLAYER", "true").lower() == "true"
    rebuild_thumbs = os.environ.get("REBUILD_THUMBS", "true").lower() == "true"

    if not keep_tag:
        print("[cleanup] ERROR: KEEP_TAG is empty; refusing to wipe all releases.")
        sys.exit(1)

    # 1) List all releases up to 200 and verify KEEP_TAG exists before deleting anything
    res = run_gh(["release", "list", "--limit", "200", "--json", "tagName"], timeout=60)
    if res.returncode != 0:
        print(f"[cleanup] ERROR listing releases: {res.stderr}")
        sys.exit(1)
    releases = json.loads(res.stdout or "[]")
    tags = [r.get("tagName", "") for r in releases if r.get("tagName")]
    print(f"[cleanup] Found {len(tags)} releases total.")

    if keep_tag not in tags:
        print(f"[cleanup] ERROR: KEEP_TAG '{keep_tag}' not found in release list! Aborting.")
        sys.exit(1)

    deleted = 0
    failed = 0
    for tag in tags:
        if tag == keep_tag:
            continue
        d = run_gh(["release", "delete", tag, "--cleanup-tag", "-y"], timeout=60)
        if d.returncode == 0:
            deleted += 1
            print(f"[cleanup] Deleted release & tag: {tag}")
        else:
            failed += 1
            print(f"[cleanup] Failed deleting {tag}: {d.stderr.strip()}")
    print(f"[cleanup] Summary: deleted={deleted}, failed={failed}, kept={keep_tag}")

    if not (rebuild_player or rebuild_thumbs):
        return

    # 2) Inspect KEEP_TAG assets
    view = run_gh(["release", "view", keep_tag, "--json", "assets"], timeout=60)
    if view.returncode != 0:
        print(f"[cleanup] ERROR inspecting {keep_tag}: {view.stderr}")
        sys.exit(1)
    assets = json.loads(view.stdout or "{}").get("assets") or []
    asset_map = {a["name"]: int(a.get("size") or 0) for a in assets if a.get("name")}
    mp4_names = sorted(n for n in asset_map if n.endswith(".mp4"))
    print(f"[cleanup] {keep_tag} has {len(mp4_names)} MP4 parts: {mp4_names}")

    work_dir = tempfile.mkdtemp(prefix="keep_rebuild_")
    try:
        # 3) Rebuild missing or tiny (<30 KB) _thumbs.jpg via fast keyframe decoding
        if rebuild_thumbs:
            for mname in mp4_names:
                bname = mname[:-4]
                tname = bname + "_thumbs.jpg"
                if asset_map.get(tname, 0) >= 30_000:
                    print(f"[thumbs] {tname} already healthy ({asset_map[tname]} bytes).")
                    continue
                print(f"[thumbs] Downloading {mname} to generate missing {tname}...")
                dl = run_gh(["release", "download", keep_tag, "-p", mname, "-D", work_dir, "--clobber"], timeout=600)
                mp4_local = os.path.join(work_dir, mname)
                if dl.returncode != 0 or not os.path.exists(mp4_local):
                    print(f"[thumbs] Failed downloading {mname}: {dl.stderr.strip()}")
                    continue
                thumb_local = os.path.join(work_dir, tname)
                ok = generate_sprite_sheet(mp4_local, thumb_local)
                try:
                    os.remove(mp4_local)
                except Exception:
                    pass
                if ok and os.path.exists(thumb_local):
                    tsz = os.path.getsize(thumb_local)
                    up = run_gh(["release", "upload", keep_tag, thumb_local, "--clobber"], timeout=120)
                    if up.returncode == 0:
                        asset_map[tname] = tsz
                        print(f"[thumbs] Uploaded {tname} ({tsz / 1024:.1f} KB)")
                    else:
                        print(f"[thumbs] Upload failed for {tname}: {up.stderr.strip()}")
                else:
                    print(f"[thumbs] Generation failed for {tname}")

        # 4) Rebuild compressed unified TikTok_Player.html (<600 KB)
        if rebuild_player and mp4_names:
            parts = []
            for idx, mname in enumerate(mp4_names):
                bname = mname[:-4]
                for ext in (".jsonl", ".json", ".srt"):
                    cand = bname + ext
                    if cand in asset_map:
                        run_gh(["release", "download", keep_tag, "-p", cand, "-D", work_dir, "--clobber"], timeout=120)
                jp_l = os.path.join(work_dir, bname + ".jsonl")
                jp = os.path.join(work_dir, bname + ".json")
                sp = os.path.join(work_dir, bname + ".srt")
                evs = load_and_merge_events(
                    jsonl_path=jp_l if os.path.exists(jp_l) else None,
                    json_path=jp if os.path.exists(jp) else None,
                    srt_path=sp if os.path.exists(sp) else None,
                )
                tname = bname + "_thumbs.jpg"
                v_url = f"https://github.com/{REPO}/releases/download/{keep_tag}/{mname}"
                t_url = f"https://github.com/{REPO}/releases/download/{keep_tag}/{tname}" if asset_map.get(tname, 0) > 0 else ""
                parts.append({"part": idx + 1, "video_url": v_url, "thumb_url": t_url, "events": evs})

            out_html = os.path.join(work_dir, "TikTok_Player.html")
            sz = build_unified_html(parts, out_html)
            print(f"[player] Rebuilt TikTok_Player.html: {sz / 1024:.1f} KB ({len(parts)} parts)")
            up = run_gh(["release", "upload", keep_tag, out_html, "--clobber"], timeout=120)
            if up.returncode != 0:
                print(f"[player] Upload failed: {up.stderr.strip()}")
                sys.exit(1)
            print("[player] Uploaded compressed TikTok_Player.html successfully.")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
