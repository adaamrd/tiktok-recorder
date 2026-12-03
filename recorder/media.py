import json
import os
import subprocess

from recorder.config import MIN_VIDEO_BYTES

MIN_VALID_THUMB_BYTES = 20_000
RAW_SUFFIXES = ("_flv.mp4", "_hls.ts")


def is_raw_stream_file(path: str) -> bool:
    return bool(path) and path.endswith(RAW_SUFFIXES)


def strip_raw_suffix(path: str) -> str | None:
    for suf in RAW_SUFFIXES:
        if path.endswith(suf):
            return path[:-len(suf)]
    return None


def find_raw_file(base_prefix: str) -> str | None:
    for suf in RAW_SUFFIXES:
        cand = base_prefix + suf
        if os.path.exists(cand):
            return cand
    return None


def ffprobe_info(path: str, timeout: int = 35) -> dict:
    if not path or not os.path.exists(path):
        return {"ok": False, "size": 0, "duration": 0.0, "has_video": False}
    size = os.path.getsize(path)
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "stream=codec_type,codec_name,width,height,duration:format=duration",
                "-of", "json", path,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return {"ok": False, "size": size, "duration": 0.0, "has_video": False}
        info = json.loads(r.stdout)
        streams = info.get("streams") or []
        vids = [
            s for s in streams
            if s.get("codec_type") == "video"
            and int(s.get("width") or 0) >= 16
            and int(s.get("height") or 0) >= 16
        ]
        fmt_dur = float((info.get("format") or {}).get("duration") or 0.0)
        vid_dur = 0.0
        if vids:
            try:
                vid_dur = float(vids[0].get("duration") or 0.0)
            except Exception:
                vid_dur = 0.0
        dur = fmt_dur if fmt_dur > 0 else vid_dur
        return {
            "ok": len(vids) > 0 and dur >= 1.0,
            "size": size,
            "duration": dur,
            "has_video": len(vids) > 0,
        }
    except Exception:
        return {"ok": False, "size": size, "duration": 0.0, "has_video": False}


def strict_verify_mp4(raw_path: str | None, mp4_path: str) -> bool:
    """Verify MP4 integrity using ffprobe duration (>=90%) and flexible size floor (>=70%)."""
    if not mp4_path or not os.path.exists(mp4_path):
        return False
    mp4_meta = ffprobe_info(mp4_path)
    if not mp4_meta["ok"] or mp4_meta["size"] < MIN_VIDEO_BYTES:
        return False

    if raw_path and os.path.exists(raw_path):
        raw_sz = os.path.getsize(raw_path)
        if raw_sz > MIN_VIDEO_BYTES:
            if mp4_meta["size"] < int(raw_sz * 0.70):
                print(f"[media] MP4 failed 70% size floor: mp4={mp4_meta['size']} raw={raw_sz}", flush=True)
                return False
            raw_meta = ffprobe_info(raw_path)
            raw_dur = raw_meta.get("duration", 0.0)
            if raw_dur >= 5.0 and mp4_meta["duration"] < (raw_dur * 0.90):
                print(
                    f"[media] MP4 failed 90% duration gate: mp4_dur={mp4_meta['duration']:.1f}s raw_dur={raw_dur:.1f}s",
                    flush=True,
                )
                return False
    return True


def remux_flv_to_mp4(raw_path: str, out_mp4: str, timeout: int = 900) -> bool:
    """Single atomic remux (FLV or HLS TS) to FastStart MP4 using only safe, non-destructive flags."""
    if not raw_path or not os.path.exists(raw_path) or os.path.getsize(raw_path) < MIN_VIDEO_BYTES:
        return False
    tmp_mp4 = f"{out_mp4}.{os.getpid()}.part.mp4"
    cmd = [
        "ffmpeg", "-y",
        "-fflags", "+genpts",
        "-abort_on", "empty_output_stream",
        "-i", raw_path,
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-c", "copy",
        "-movflags", "+faststart",
        "-f", "mp4",
        tmp_mp4,
    ]
    try:
        res = subprocess.run(
            cmd,
            check=False,
            timeout=timeout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode == 0 and strict_verify_mp4(raw_path, tmp_mp4):
            os.replace(tmp_mp4, out_mp4)
            return True
        err_tail = (res.stderr or "").strip().splitlines()[-3:]
        print(f"[media] Remux failed gate (rc={res.returncode}): {' | '.join(err_tail)}", flush=True)
    except Exception as exc:
        print(f"[media] Remux exception: {exc}", flush=True)
    if os.path.exists(tmp_mp4):
        try:
            os.remove(tmp_mp4)
        except Exception:
            pass
    return False


def generate_sprite_sheet(mp4_path: str, out_jpg: str, timeout: int = 180) -> bool:
    """Generate 10x10 preview sprite quickly by decoding keyframes only (-skip_frame nokey)."""
    if not mp4_path or not os.path.exists(mp4_path):
        return False
    meta = ffprobe_info(mp4_path)
    dur = meta.get("duration", 0.0)
    if dur <= 1.0:
        dur = 600.0
    interval = max(1.0, dur / 100.0)
    vf = (
        f"fps=1/{interval:.3f},"
        "scale=100:140:force_original_aspect_ratio=decrease,"
        "pad=100:140:(ow-iw)/2:(oh-ih)/2,"
        "tile=10x10"
    )

    def _run(extra_input_args: list[str], tmo: int) -> bool:
        cmd = [
            "ffmpeg", "-y",
            *extra_input_args,
            "-i", mp4_path,
            "-an", "-sn", "-dn",
            "-vf", vf,
            "-frames:v", "1",
            "-q:v", "5",
            out_jpg,
        ]
        try:
            res = subprocess.run(
                cmd,
                check=False,
                timeout=tmo,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return (
                res.returncode == 0
                and os.path.exists(out_jpg)
                and os.path.getsize(out_jpg) >= MIN_VALID_THUMB_BYTES
            )
        except Exception:
            return False

    if _run(["-skip_frame", "nokey"], timeout):
        return True

    if dur < 900.0 and _run([], 90):
        return True

    if os.path.exists(out_jpg) and os.path.getsize(out_jpg) < MIN_VALID_THUMB_BYTES:
        try:
            os.remove(out_jpg)
        except Exception:
            pass
    return False
