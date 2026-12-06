import json
import os
import shutil
import subprocess
import sys
import tempfile

from recorder.config import REPO
from recorder.media import MIN_VALID_THUMB_BYTES, generate_sprite_sheet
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


def rebuild_release_player(tag: str) -> None:
    vr = run_gh(["release", "view", tag, "--json", "assets"], timeout=60)
    if vr.returncode != 0 or not vr.stdout.strip():
        print(f"[rebuild] Release {tag} not found; skipping rebuild.", flush=True)
        return
    assets = json.loads(vr.stdout).get("assets") or []
    asset_map = {a["name"]: int(a.get("size") or 0) for a in assets if a.get("name")}
    mp4_names = sorted([
        n for n in asset_map
        if n.endswith(".mp4") and not n.startswith("LIVE_PREVIEW_") and not n.endswith("_sd.mp4")
    ])
    if not mp4_names:
        print(f"[rebuild] No MP4 assets in {tag}.", flush=True)
        return

    work_dir = tempfile.mkdtemp(prefix=f"rebuild_{tag}_")
    try:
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
