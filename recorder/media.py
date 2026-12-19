from concurrent.futures import ThreadPoolExecutor
import csv
import json
import math
import os
import shutil
import subprocess
import tempfile

from recorder.config import (
    HARD_ASSET_CAP_BYTES,
    MIN_VIDEO_BYTES,
    PREVIEW_MIN_STREAM_BYTES,
    SPLIT_SIZE_BYTES,
    TARGET_SEGMENT_BYTES,
)

MIN_VALID_THUMB_BYTES = 12_000
PREFERRED_THUMB_BYTES = 40_000
MIN_VALID_AUDIO_BYTES = 50_000
RAW_SUFFIXES = ("_flv.mp4", "_hls.ts")


def get_free_disk_bytes(path: str = ".") -> int:
    try:
        return shutil.disk_usage(path).free
    except Exception:
        return 0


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
        return {"ok": False, "size": 0, "duration": 0.0, "start_time": 0.0, "has_video": False}
    size = os.path.getsize(path)
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "stream=codec_type,codec_name,width,height,duration,start_time:format=duration,start_time",
                "-of", "json", path,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return {"ok": False, "size": size, "duration": 0.0, "start_time": 0.0, "has_video": False}
        info = json.loads(r.stdout)
        streams = info.get("streams") or []
        vids = [
            s for s in streams
            if s.get("codec_type") == "video"
            and int(s.get("width") or 0) >= 16
            and int(s.get("height") or 0) >= 16
        ]
        fmt = info.get("format") or {}
        fmt_dur = float(fmt.get("duration") or 0.0)
        try:
            fmt_start = max(0.0, float(fmt.get("start_time") or 0.0))
        except Exception:
            fmt_start = 0.0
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
            "start_time": fmt_start,
            "has_video": len(vids) > 0,
        }
    except Exception:
        return {"ok": False, "size": size, "duration": 0.0, "start_time": 0.0, "has_video": False}


def _effective_raw_duration(raw_meta: dict) -> float:
    dur = float(raw_meta.get("duration") or 0.0)
    st = max(0.0, float(raw_meta.get("start_time") or 0.0))
    if st > 0.0 and dur > st + 1.0:
        return dur - st
    return dur


def strict_verify_mp4(raw_path: str | None, mp4_path: str) -> bool:
    """Verify MP4 integrity using ffprobe duration (>=90%) and size floor (>=70%), handling mid-stream FLV PTS offsets."""
    if not mp4_path or not os.path.exists(mp4_path):
        return False
    mp4_meta = ffprobe_info(mp4_path)
    if not mp4_meta["ok"] or mp4_meta["size"] < MIN_VIDEO_BYTES:
        return False

    if raw_path and os.path.exists(raw_path):
        raw_sz = os.path.getsize(raw_path)
        if raw_sz > MIN_VIDEO_BYTES:
            size_ratio = mp4_meta["size"] / float(raw_sz)
            if size_ratio < 0.70:
                print(f"[media] MP4 failed 70% size floor: mp4={mp4_meta['size']} raw={raw_sz}", flush=True)
                return False
            raw_meta = ffprobe_info(raw_path)
            eff_raw_dur = _effective_raw_duration(raw_meta)
            if eff_raw_dur >= 5.0 and mp4_meta["duration"] < (eff_raw_dur * 0.90):
                # Mid-stream TikTok FLV streams carry a 0s sequence header + live PTS hours into the broadcast,
                # inflating ffprobe's raw duration far above actual media length. If >= 90% of raw bytes remuxed
                # cleanly into a valid MP4, no video was lost.
                if size_ratio >= 0.90:
                    print(
                        f"[media] Mid-stream FLV timestamp offset detected "
                        f"(raw_dur={eff_raw_dur:.1f}s vs true mp4_dur={mp4_meta['duration']:.1f}s, "
                        f"size_ratio={size_ratio:.3f}); accepting verified MP4.",
                        flush=True,
                    )
                else:
                    print(
                        f"[media] MP4 failed 90% duration gate: mp4_dur={mp4_meta['duration']:.1f}s "
                        f"raw_dur={eff_raw_dur:.1f}s size_ratio={size_ratio:.3f}",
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
        "-avoid_negative_ts", "make_zero",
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


def extract_audio_m4a(mp4_path: str, out_m4a: str, timeout: int = 120) -> bool:
    """Zero-CPU audio track extraction (-vn -c:a copy) for ultra-low bandwidth listening."""
    if not mp4_path or not os.path.exists(mp4_path):
        return False
    tmp_m4a = f"{out_m4a}.{os.getpid()}.part.m4a"
    cmd = [
        "ffmpeg", "-y",
        "-i", mp4_path,
        "-vn",
        "-map", "0:a:0",
        "-c:a", "copy",
        "-avoid_negative_ts", "make_zero",
        "-movflags", "+faststart",
        "-f", "mp4",
        tmp_m4a,
    ]
    try:
        res = subprocess.run(
            cmd,
            check=False,
            timeout=timeout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 0 and os.path.exists(tmp_m4a) and os.path.getsize(tmp_m4a) >= MIN_VALID_AUDIO_BYTES:
            os.replace(tmp_m4a, out_m4a)
            return True
    except Exception:
        pass
    if os.path.exists(tmp_m4a):
        try:
            os.remove(tmp_m4a)
        except Exception:
            pass
    return False


def remux_sd_segment(
    sd_raw_path: str,
    out_sd_mp4: str,
    start_sec: float = 0.0,
    duration_sec: float | None = None,
    is_full: bool = True,
    timeout: int = 360,
) -> bool:
    """Zero-CPU remux/slice of the secondary SD/LD capture aligned to an Origin segment."""
    if not sd_raw_path or not os.path.exists(sd_raw_path) or os.path.getsize(sd_raw_path) < MIN_VIDEO_BYTES:
        return False
    tmp_mp4 = f"{out_sd_mp4}.{os.getpid()}.part.mp4"
    seek_args: list[str] = []
    dur_args: list[str] = []
    if not is_full:
        if start_sec > 0.5:
            seek_args = ["-ss", f"{start_sec:.2f}"]
        if duration_sec and duration_sec > 5.0:
            dur_args = ["-t", f"{duration_sec:.2f}"]
    cmd = [
        "ffmpeg", "-y",
        "-fflags", "+genpts",
        *seek_args,
        "-i", sd_raw_path,
        *dur_args,
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-c", "copy",
        "-avoid_negative_ts", "make_zero",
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
            stderr=subprocess.DEVNULL,
        )
        meta = ffprobe_info(tmp_mp4)
        if res.returncode == 0 and meta["ok"] and MIN_VIDEO_BYTES <= meta["size"] <= HARD_ASSET_CAP_BYTES:
            os.replace(tmp_mp4, out_sd_mp4)
            return True
    except Exception:
        pass
    if os.path.exists(tmp_mp4):
        try:
            os.remove(tmp_mp4)
        except Exception:
            pass
    return False


def _run_keyframe_segment_split(raw_path: str, out_dir: str, tmp_stem: str, seg_time: int, timeout: int = 1200) -> list[dict]:
    """Split raw stream into exact keyframe-aligned FastStart MP4 parts (0.00s gap, 0-based PTS)."""
    csv_path = os.path.join(out_dir, f"{tmp_stem}.{os.getpid()}.segments.csv")
    seg_pattern = os.path.join(out_dir, f"{tmp_stem}_p%02d.{os.getpid()}.part.mp4")
    cmd = [
        "ffmpeg", "-y",
        "-fflags", "+genpts",
        "-i", raw_path,
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-c", "copy",
        "-f", "segment",
        "-segment_time", str(max(60, int(seg_time))),
        "-segment_start_number", "1",
        "-segment_format", "mp4",
        "-segment_format_options", "movflags=+faststart",
        "-reset_timestamps", "1",
        "-avoid_negative_ts", "make_zero",
        "-segment_list", csv_path,
        "-segment_list_type", "csv",
        seg_pattern,
    ]
    created: list[str] = []
    try:
        res = subprocess.run(
            cmd,
            check=False,
            timeout=timeout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0 or not os.path.exists(csv_path):
            err_tail = (res.stderr or "").strip().splitlines()[-3:]
            print(f"[media] Segment split failed (rc={res.returncode}): {' | '.join(err_tail)}", flush=True)
            return []
        rows: list[dict] = []
        with open(csv_path, "r", encoding="utf-8", errors="ignore") as cf:
            for line in csv.reader(cf):
                if len(line) < 3:
                    continue
                fname = line[0].strip()
                fpath = fname if os.path.isabs(fname) else os.path.join(out_dir, os.path.basename(fname))
                if not os.path.exists(fpath):
                    continue
                created.append(fpath)
                meta = ffprobe_info(fpath)
                if not meta["ok"] or meta["size"] < MIN_VIDEO_BYTES:
                    continue
                try:
                    st_s = float(line[1])
                    en_s = float(line[2])
                except Exception:
                    st_s, en_s = 0.0, meta["duration"]
                rows.append({
                    "tmp_mp4": fpath,
                    "raw_start": st_s,
                    "raw_end": en_s,
                    "duration": meta["duration"],
                    "size": meta["size"],
                })
        return rows
    except Exception as exc:
        print(f"[media] Segment split exception: {exc}", flush=True)
        for p in created:
            try:
                os.remove(p)
            except Exception:
                pass
        return []
    finally:
        if os.path.exists(csv_path):
            try:
                os.remove(csv_path)
            except Exception:
                pass


def _cleanup_seg_temps(rows: list[dict]) -> None:
    for r in rows:
        p = r.get("tmp_mp4")
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except Exception:
                pass


def remux_and_split_if_needed(raw_path: str, clean_prefix: str) -> list[dict]:
    """
    Convert raw FLV/TS into one verified FastStart MP4 if <= 1.85 GB,
    or exact keyframe-split FastStart MP4 parts (0.00s gap) if > 1.85 GB.
    Returns list of {'mp4': str, 'start': float, 'end': float, 'duration': float}.
    """
    if not raw_path or not os.path.exists(raw_path):
        return []
    raw_sz = os.path.getsize(raw_path)
    if raw_sz < MIN_VIDEO_BYTES:
        return []

    single_mp4 = clean_prefix + ".mp4"
    if raw_sz <= SPLIT_SIZE_BYTES:
        if remux_flv_to_mp4(raw_path, single_mp4):
            meta = ffprobe_info(single_mp4)
            if meta["size"] <= HARD_ASSET_CAP_BYTES:
                return [{"mp4": single_mp4, "start": 0.0, "end": meta["duration"], "duration": meta["duration"]}]
            raw_path_for_split = single_mp4
            raw_sz_for_split = meta["size"]
        else:
            return []
    else:
        raw_path_for_split = raw_path
        raw_sz_for_split = raw_sz

    raw_meta = ffprobe_info(raw_path_for_split)
    eff_raw_dur = _effective_raw_duration(raw_meta)
    # Guard against mid-stream FLV timestamp offsets inflating duration for segment_time sizing
    if eff_raw_dur > 60.0 and (raw_sz_for_split / eff_raw_dur) < 75_000.0:
        est_base_dur = max(600.0, raw_sz_for_split / 215_000.0)
    else:
        est_base_dur = eff_raw_dur
    out_dir = os.path.dirname(clean_prefix)
    tmp_stem = os.path.basename(clean_prefix)

    n_parts = max(2, math.ceil(raw_sz_for_split / float(TARGET_SEGMENT_BYTES)))
    rows: list[dict] = []
    for attempt in range(3):
        est_dur = est_base_dur if est_base_dur >= 60.0 else (n_parts * 3600.0)
        seg_time = max(120, int(math.ceil(est_dur / float(n_parts))))
        rows = _run_keyframe_segment_split(raw_path_for_split, out_dir, f"{tmp_stem}_a{attempt}", seg_time)
        if not rows:
            break
        tot_sz = sum(r["size"] for r in rows)
        tot_dur = sum(r["duration"] for r in rows)
        max_seg_sz = max(r["size"] for r in rows)
        size_ratio = tot_sz / float(max(1, raw_sz_for_split))
        size_ok = size_ratio >= 0.70
        dur_ok = (eff_raw_dur < 5.0) or (tot_dur >= eff_raw_dur * 0.90) or (size_ratio >= 0.90)
        if size_ok and dur_ok and max_seg_sz <= HARD_ASSET_CAP_BYTES:
            break
        print(
            f"[media] Split attempt {attempt + 1} check: parts={len(rows)} max_mb={max_seg_sz/1e6:.1f} "
            f"size_ok={size_ok} dur_ok={dur_ok} ratio={size_ratio:.3f}",
            flush=True,
        )
        _cleanup_seg_temps(rows)
        rows = []
        if max_seg_sz > HARD_ASSET_CAP_BYTES:
            n_parts += 1
        else:
            break

    if raw_path_for_split == single_mp4 and os.path.exists(single_mp4):
        try:
            os.remove(single_mp4)
        except Exception:
            pass

    if not rows:
        return []

    first_raw_start = rows[0]["raw_start"]
    csv_span = max(0.0, rows[-1]["raw_end"] - first_raw_start)
    sum_dur = sum(r["duration"] for r in rows)
    use_csv_times = csv_span > 0 and abs(csv_span - sum_dur) <= max(30.0, sum_dur * 0.20)

    results: list[dict] = []
    cum = 0.0
    for idx, r in enumerate(rows, start=1):
        final_mp4 = f"{clean_prefix}_p{idx:02d}.mp4" if len(rows) > 1 else single_mp4
        os.replace(r["tmp_mp4"], final_mp4)
        if use_csv_times:
            rel_start = max(0.0, r["raw_start"] - first_raw_start)
            rel_end = max(rel_start + 1.0, r["raw_end"] - first_raw_start)
        else:
            rel_start = cum
            rel_end = cum + r["duration"]
            cum = rel_end
        results.append({
            "mp4": final_mp4,
            "start": rel_start,
            "end": rel_end,
            "duration": r["duration"],
        })
    print(f"[media] Zero-gap keyframe split succeeded: {len(results)} parts from {raw_sz/1e6:.1f} MB", flush=True)
    return results


def remux_preview_snapshot(active_raw: str, work_dir: str, out_mp4: str, timeout: int = 300) -> tuple[bool, float]:
    """
    Freeze-copy exact current bytes of a live raw stream and remux to FastStart MP4.
    Never locks or interrupts the active recorder. Returns (ok, chat_start_offset_sec).
    """
    if not active_raw or not os.path.exists(active_raw):
        return False, 0.0
    snap_bytes = os.path.getsize(active_raw)
    if snap_bytes < PREVIEW_MIN_STREAM_BYTES:
        return False, 0.0

    suffix = "_hls.ts" if active_raw.endswith("_hls.ts") else "_flv.mp4"
    tmp_raw = os.path.join(work_dir, f"snap_raw{suffix}")
    tmp_mp4 = os.path.join(work_dir, "snap_out.part.mp4")
    chat_offset = 0.0
    try:
        remaining = snap_bytes
        with open(active_raw, "rb") as src, open(tmp_raw, "wb") as dst:
            while remaining > 0:
                chunk = src.read(min(4 * 1024 * 1024, remaining))
                if not chunk:
                    break
                dst.write(chunk)
                remaining -= len(chunk)

        input_seek: list[str] = []
        if snap_bytes > 1_800_000_000:
            meta_raw = ffprobe_info(tmp_raw)
            dur_raw = _effective_raw_duration(meta_raw)
            if dur_raw > 600.0 and (snap_bytes / dur_raw) >= 75_000.0:
                keep_dur = max(600.0, dur_raw * (1_650_000_000.0 / float(snap_bytes)))
                chat_offset = max(0.0, dur_raw - keep_dur)
                input_seek = ["-ss", f"{chat_offset:.2f}"]

        cmd = [
            "ffmpeg", "-y",
            "-fflags", "+genpts",
            *input_seek,
            "-i", tmp_raw,
            "-map", "0:v:0",
            "-map", "0:a:0?",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            "-movflags", "+faststart",
            "-f", "mp4",
            tmp_mp4,
        ]
        res = subprocess.run(
            cmd,
            check=False,
            timeout=timeout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        meta = ffprobe_info(tmp_mp4)
        if res.returncode == 0 and meta["ok"] and MIN_VIDEO_BYTES <= meta["size"] <= HARD_ASSET_CAP_BYTES:
            os.replace(tmp_mp4, out_mp4)
            return True, chat_offset
        return False, 0.0
    except Exception as exc:
        print(f"[media] Preview snapshot error: {exc}", flush=True)
        return False, 0.0
    finally:
        for p in (tmp_raw, tmp_mp4):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass


def _generate_sprite_via_fast_seek(mp4_path: str, out_jpg: str, dur: float, min_bytes: int) -> bool:
    """Fast O(1)-seek 100-frame sampler + tile stitcher (works on 1.9 GB HEVC/H264 MP4s in ~8-15s)."""
    tmp_dir = tempfile.mkdtemp(prefix="sprite_seek_")
    try:
        safe_dur = max(2.0, dur)
        vf_one = "scale=100:140:force_original_aspect_ratio=decrease,pad=100:140:(ow-iw)/2:(oh-ih)/2"

        def _grab(idx: int) -> bool:
            ts = max(0.0, min(safe_dur - 0.4, (idx + 0.5) * safe_dur / 100.0))
            dst = os.path.join(tmp_dir, f"f_{idx:03d}.jpg")
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-err_detect", "ignore_err",
                "-ss", f"{ts:.2f}",
                "-i", mp4_path,
                "-an", "-sn", "-dn",
                "-frames:v", "1",
                "-vf", vf_one,
                "-q:v", "5",
                dst,
            ]
            try:
                r = subprocess.run(cmd, check=False, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return r.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 400
            except Exception:
                return False

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_grab, range(100)))

        good_indices = [i for i, ok in enumerate(results) if ok]
        if len(good_indices) < 25:
            return False

        last_good = os.path.join(tmp_dir, f"f_{good_indices[0]:03d}.jpg")
        for i in range(100):
            fp = os.path.join(tmp_dir, f"f_{i:03d}.jpg")
            if results[i] and os.path.exists(fp):
                last_good = fp
            else:
                try:
                    shutil.copyfile(last_good, fp)
                except Exception:
                    pass

        stitch_cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-framerate", "1",
            "-i", os.path.join(tmp_dir, "f_%03d.jpg"),
            "-vf", "tile=10x10",
            "-frames:v", "1",
            "-q:v", "5",
            out_jpg,
        ]
        res = subprocess.run(stitch_cmd, check=False, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return res.returncode == 0 and os.path.exists(out_jpg) and os.path.getsize(out_jpg) >= min_bytes
    except Exception:
        return False
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def generate_sprite_sheet(mp4_path: str, out_jpg: str, timeout: int = 180) -> bool:
    """Generate 10x10 preview sprite quickly with PTS normalization and noref fallback."""
    if not mp4_path or not os.path.exists(mp4_path):
        return False
    meta = ffprobe_info(mp4_path)
    dur = meta.get("duration", 0.0)
    if dur <= 1.0:
        dur = 600.0
    interval = max(1.0, dur / 100.0)
    vf = (
        "setpts=PTS-STARTPTS,"
        f"fps=1/{interval:.3f},"
        "scale=100:140:force_original_aspect_ratio=decrease,"
        "pad=100:140:(ow-iw)/2:(oh-ih)/2,"
        "tile=10x10"
    )

    def _run(extra_input_args: list[str], tmo: int, min_bytes: int = PREFERRED_THUMB_BYTES) -> bool:
        cmd = [
            "ffmpeg", "-y",
            "-err_detect", "ignore_err",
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
                and os.path.getsize(out_jpg) >= min_bytes
            )
        except Exception:
            return False

    if _run(["-skip_frame", "nokey"], timeout, PREFERRED_THUMB_BYTES):
        return True

    # Fast O(1) keyframe-seek 100-frame sampler + tile stitch (never times out on 1-2 GB HEVC/H264 MP4s)
    if _generate_sprite_via_fast_seek(mp4_path, out_jpg, dur, PREFERRED_THUMB_BYTES if dur >= 120.0 else MIN_VALID_THUMB_BYTES):
        return True

    if dur < 1800.0 and _run(["-skip_frame", "noref"], max(120, timeout), PREFERRED_THUMB_BYTES):
        return True

    if dur < 1200.0 and _run([], 100, MIN_VALID_THUMB_BYTES):
        return True

    if os.path.exists(out_jpg) and os.path.getsize(out_jpg) >= MIN_VALID_THUMB_BYTES:
        return True

    if os.path.exists(out_jpg):
        try:
            os.remove(out_jpg)
        except Exception:
            pass
    return False
