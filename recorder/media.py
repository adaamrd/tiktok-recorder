import json
import os
import subprocess

from recorder.config import MIN_VIDEO_BYTES


def probe_media(path: str) -> dict | None:
    if not path or not os.path.exists(path):
        return None
    try:
        r = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height,duration:format=duration",
                "-of",
                "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=45,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        info = json.loads(r.stdout)
        streams = info.get("streams") or []
        vids = [
            s
            for s in streams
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
            "has_video": len(vids) > 0,
            "width": int(vids[0].get("width") or 0) if vids else 0,
            "height": int(vids[0].get("height") or 0) if vids else 0,
            "vcodec": vids[0].get("codec_name", "") if vids else "",
            "duration": dur,
            "size": os.path.getsize(path),
        }
    except Exception:
        return None


def strict_verify_mp4(raw_path: str | None, mp4_path: str) -> bool:
    """Verify remuxed MP4 using ffprobe duration (>=90% of raw) and flexible size floor (>=70% of raw)."""
    if not mp4_path or not os.path.exists(mp4_path):
        return False
    mp4_info = probe_media(mp4_path)
    if not mp4_info or not mp4_info["has_video"]:
        return False
    if mp4_info["size"] < MIN_VIDEO_BYTES or mp4_info["duration"] < 1.0:
        return False

    if raw_path and os.path.exists(raw_path):
        raw_sz = os.path.getsize(raw_path)
        if raw_sz > MIN_VIDEO_BYTES and mp4_info["size"] < int(raw_sz * 0.70):
            return False
        raw_info = probe_media(raw_path)
        if raw_info and raw_info["duration"] >= 2.0:
            if mp4_info["duration"] < raw_info["duration"] * 0.90:
                return False
    return True


def remux_flv_to_mp4(raw_flv: str, out_mp4: str) -> bool:
    """Single-pass atomic remux to FastStart MP4 using safe FFmpeg flags only."""
    if not raw_flv or not os.path.exists(raw_flv) or os.path.getsize(raw_flv) < MIN_VIDEO_BYTES:
        return False
    tmp_mp4 = f"{out_mp4}.{os.getpid()}.part.mp4"
    try:
        res = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-fflags",
                "+genpts",
                "-abort_on",
                "empty_output_stream",
                "-i",
                raw_flv,
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                tmp_mp4,
            ],
            check=False,
            timeout=900,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode == 0 and strict_verify_mp4(raw_flv, tmp_mp4):
            os.replace(tmp_mp4, out_mp4)
            return True
    except Exception:
        pass
    if os.path.exists(tmp_mp4):
        try:
            os.remove(tmp_mp4)
        except Exception:
            pass
    return False


def generate_sprite_sheet(mp4_path: str, out_jpg: str) -> bool:
    """Generate a 10x10 thumbnail sprite sheet rapidly using keyframe-only decoding (-skip_frame nokey)."""
    info = probe_media(mp4_path)
    dur = float(info["duration"]) if (info and info["duration"] > 1.0) else 3600.0
    step = max(0.25, (dur * 0.99) / 100.0)
    vf = (
        f"fps=1/{step:.4f},"
        "scale=100:140:force_original_aspect_ratio=decrease,"
        "pad=100:140:(ow-iw)/2:(oh-ih)/2,"
        "tile=10x10"
    )
    tmp_jpg = f"{out_jpg}.{os.getpid()}.tmp.jpg"
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-skip_frame",
                "nokey",
                "-i",
                mp4_path,
                "-an",
                "-sn",
                "-dn",
                "-vf",
                vf,
                "-frames:v",
                "1",
                "-q:v",
                "5",
                tmp_jpg,
            ],
            check=False,
            timeout=180,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if os.path.exists(tmp_jpg) and os.path.getsize(tmp_jpg) >= 8000:
            os.replace(tmp_jpg, out_jpg)
            return True
    except Exception:
        pass
    if os.path.exists(tmp_jpg):
        try:
            os.remove(tmp_jpg)
        except Exception:
            pass
    return False
