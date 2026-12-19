import glob
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime

from recorder.chat_client import flush_pre_events, start_chat_thread
from recorder.config import (
    DISK_RELIEF_THRESHOLD_BYTES,
    FAST_POLL_SEC,
    FAST_RETRY_SEC,
    MAX_CONCURRENT_GUESTS,
    TIKREC_MIN_GAP_SEC,
    MAX_CONTINUOUS_RAW_BYTES,
    MIN_FREE_DISK_BYTES,
    MIN_VIDEO_BYTES,
    MULTI_STREAM_PREVIEW_MIN_FREE_BYTES,
    MULTI_STREAM_SD_MIN_FREE_BYTES,
    MULTI_STREAM_THREE_MAX_RAW_BYTES,
    MULTI_STREAM_TWO_MAX_RAW_BYTES,
    OUT_DIR,
    PREVIEW_COOLDOWN_SEC,
    PREVIEW_INTERVAL_SEC,
    PREVIEW_MIN_FREE_DISK_BYTES,
    PREVIEW_MIN_STREAM_BYTES,
    SNAPSHOT_POLL_INTERVAL_SEC,
    STALL_TIMEOUT_SEC,
    get_cookie_bundle,
    get_initial_users,
    get_max_seconds,
    validate_cookie_jar,
    write_upstream_cookies_json,
)
from recorder.guest_hunter import GuestHunter
from recorder.media import (
    RAW_SUFFIXES,
    find_raw_file,
    get_free_disk_bytes,
    is_raw_stream_file,
    strip_raw_suffix,
)
from recorder.release_manager import ReleaseManager
from recorder.sd_capture import SDCapture

HANDOFF_LEAD_SEC = 120
DISK_RELIEF_COOLDOWN_SEC = 60

stop_requested = False
state: dict[str, dict] = {}
state_lock = threading.Lock()
users_list: list[str] = []


def _handle_signal(signum, frame):
    global stop_requested
    stop_requested = True


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


def _is_file_open_by_pid(pid: int | None, filepath: str) -> bool:
    if not pid:
        return False
    target = os.path.realpath(filepath)
    fd_dir = f"/proc/{pid}/fd"
    if not os.path.isdir(fd_dir):
        return False
    try:
        for entry in os.listdir(fd_dir):
            try:
                if os.path.realpath(os.path.join(fd_dir, entry)) == target:
                    return True
            except Exception:
                continue
    except Exception:
        pass
    try:
        for p_entry in os.listdir("/proc"):
            if not p_entry.isdigit():
                continue
            stat_p = f"/proc/{p_entry}/stat"
            try:
                with open(stat_p, "r", encoding="utf-8", errors="ignore") as sf:
                    parts = sf.read().rsplit(")", 1)[1].split()
                    ppid = int(parts[1])
                if ppid == pid:
                    c_fd = f"/proc/{p_entry}/fd"
                    for e in os.listdir(c_fd):
                        if os.path.realpath(os.path.join(c_fd, e)) == target:
                            return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _get_latest_snapshot_run_id(since_ts: float) -> int | None:
    """Check if snapshot_now.yml was dispatched after since_ts (zero-cost signaling)."""
    try:
        r = subprocess.run(
            ["gh", "run", "list", "--workflow=snapshot_now.yml", "--limit", "1", "--json", "databaseId,createdAt"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        runs = json.loads(r.stdout)
        if not runs:
            return None
        rid = int(runs[0].get("databaseId") or 0)
        cts = datetime.fromisoformat(str(runs[0].get("createdAt", "")).replace("Z", "+00:00")).timestamp()
        if rid > 0 and cts >= since_ts:
            return rid
    except Exception:
        pass
    return None


def _dispatch_overlap_successor() -> None:
    """Start next runner on alternate A/B slot ~75s before cycle end to eliminate handoff gap."""
    try:
        cur_run_id = int(os.environ.get("GITHUB_RUN_ID") or 0)
        cur_slot = (os.environ.get("RUN_SLOT") or "A").strip().upper()
        next_slot = "B" if cur_slot == "A" else "A"
        extra_host = (os.environ.get("EXTRA_HOST") or "").strip()

        r = subprocess.run(
            ["gh", "run", "list", "--workflow=recorder.yml", "--limit", "15", "--json", "databaseId,status"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if r.returncode == 0 and r.stdout.strip():
            runs = json.loads(r.stdout)
            other_active = [
                x for x in runs
                if int(x.get("databaseId") or 0) != cur_run_id
                and x.get("status") in ("in_progress", "queued", "waiting", "pending")
            ]
            if other_active:
                print(f"[main] Successor already active/queued ({len(other_active)}); skipping overlap dispatch.", flush=True)
                return

        cmd = [
            "gh", "workflow", "run", "recorder.yml",
            "-f", "hours=5",
            "-f", f"extra_host={extra_host}",
            "-f", f"slot={next_slot}",
            "-f", f"handoff_from={cur_run_id}",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        if res.returncode == 0:
            print(f"[main] Dispatched zero-gap overlap successor on slot {next_slot} (~{HANDOFF_LEAD_SEC}s lead).", flush=True)
        else:
            print(f"[main] Overlap dispatch warning: {(res.stderr or '').strip()}", flush=True)
    except Exception as exc:
        print(f"[main] Overlap dispatch error: {exc}", flush=True)


def spawn_recorder_proc(u: str, u_dir: str) -> subprocess.Popen:
    venv_py = os.path.abspath(os.path.join("tiktok-live-recorder", ".venv", "bin", "python"))
    if os.path.isfile(venv_py):
        cmd = [
            venv_py, "src/main.py",
            "-user", u, "-mode", "automatic", "-automatic_interval", "1",
            "-no-update-check", "-output", u_dir,
        ]
    else:
        cmd = [
            os.path.expanduser("~/.local/bin/uv"), "run", "python", "src/main.py",
            "-user", u, "-mode", "automatic", "-automatic_interval", "1",
            "-no-update-check", "-output", u_dir,
        ]
    clean_env = {
        k: v for k, v in os.environ.items()
        if k not in ("GH_TOKEN", "TIKTOK_COOKIES", "EULERSTREAM_API_KEY", "SIGN_API_KEY")
    }
    clean_env.setdefault("FAST_POLL_SEC", str(FAST_POLL_SEC))
    clean_env.setdefault("FAST_RETRY_SEC", str(FAST_RETRY_SEC))
    clean_env.setdefault("TIKREC_MIN_GAP_SEC", str(TIKREC_MIN_GAP_SEC))
    return subprocess.Popen(cmd, cwd="tiktok-live-recorder", env=clean_env, start_new_session=True)


def graceful_stop(proc: subprocess.Popen | None, active_file: str | None = None, wait_sec: int = 8) -> None:
    """Flush active FLV/TS via SIGINT then immediately terminate -mode automatic before it spawns a junk clip."""
    if not proc or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGINT)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass

    t0 = time.time()
    deadline = t0 + min(wait_sec, 6)
    closed_at = None
    while time.time() < deadline:
        if proc.poll() is not None:
            return
        if active_file:
            if not _is_file_open_by_pid(proc.pid, active_file):
                if closed_at is None:
                    closed_at = time.time()
                elif time.time() - closed_at >= 0.6:
                    break
        elif time.time() - t0 >= 1.5:
            break
        time.sleep(0.25)

    for sig, tmo in ((signal.SIGTERM, 5), (signal.SIGKILL, 3)):
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=tmo)
            return
        except Exception:
            pass


def seal_and_detach_active(st: dict) -> str | None:
    with st["lock"]:
        finished = st.get("active_flv")
        start_ts = st.get("start")
        sd_cap = st.get("sd_cap")
        st["sd_cap"] = None
        if finished:
            st["retired"].add(finished)
        st["srt"] = None
        st["jsonl"] = None
        st["start"] = None
        st["active_flv"] = None
    if sd_cap is not None:
        try:
            sd_cap.stop(wait_sec=4.0)
            if finished and start_ts and sd_cap.start_ts:
                bp = strip_raw_suffix(finished)
                if bp:
                    offset = max(0.0, sd_cap.start_ts - start_ts)
                    with open(bp + ".sd_meta.json", "w", encoding="utf-8") as mf:
                        json.dump({"sd_offset": round(offset, 2)}, mf)
        except Exception:
            pass
    return finished


def collect_pending_bases(u_dir: str) -> list[str]:
    bases = set()
    for suf in RAW_SUFFIXES:
        for raw in glob.glob(os.path.join(u_dir, f"*{suf}")):
            if os.path.exists(raw) and os.path.getsize(raw) > MIN_VIDEO_BYTES:
                bp = strip_raw_suffix(raw)
                if bp:
                    bases.add(bp)
    for mp4 in glob.glob(os.path.join(u_dir, "*.mp4")):
        bname = os.path.basename(mp4)
        if (
            not bname.startswith("LIVE_PREVIEW_")
            and not bname.endswith("_sd.mp4")
            and not is_raw_stream_file(mp4)
            and not mp4.endswith(".part.mp4")
            and os.path.exists(mp4)
            and os.path.getsize(mp4) > MIN_VIDEO_BYTES
        ):
            bases.add(mp4[:-4])
    return sorted(bases)


def _effective_max_raw_bytes(active_count: int) -> int:
    if active_count >= 3:
        return MULTI_STREAM_THREE_MAX_RAW_BYTES
    if active_count == 2:
        return MULTI_STREAM_TWO_MAX_RAW_BYTES
    return MAX_CONTINUOUS_RAW_BYTES


def _shed_running_sd_sidecars(cur_users: list[str], reason: str) -> None:
    for u in cur_users:
        with state_lock:
            st = state.get(u)
        if not st:
            continue
        with st["lock"]:
            sd_cap = st.get("sd_cap")
            st["sd_cap"] = None
        if sd_cap is not None:
            try:
                sd_cap.stop(wait_sec=3.0)
                if sd_cap.out_raw_path and os.path.exists(sd_cap.out_raw_path):
                    sz_mb = os.path.getsize(sd_cap.out_raw_path) / 1e6
                    os.remove(sd_cap.out_raw_path)
                    print(f"[governor:{u}] Shed SD sidecar ({sz_mb:.1f} MB, {reason}) to protect Origin.", flush=True)
                else:
                    print(f"[governor:{u}] Stopped SD sidecar ({reason}) to protect Origin.", flush=True)
            except Exception:
                pass


def main() -> None:
    global stop_requested
    os.makedirs(OUT_DIR, exist_ok=True)
    cookie_jar, sid, idc, ms_token = get_cookie_bundle()
    if os.environ.get("FLUSH_ONLY") != "1":
        cookies_valid = validate_cookie_jar(cookie_jar, idc, ms_token) if sid else False
        if cookies_valid:
            print("[main] Startup cookie check: VALID -> injecting into upstream.", flush=True)
            write_upstream_cookies_json(sid, idc)
        else:
            if sid:
                print("[main] Startup cookie check: EXPIRED/REJECTED -> upstream using clean anonymous mode.", flush=True)
            write_upstream_cookies_json("", idc)

    def is_global_stop() -> bool:
        return stop_requested

    if os.environ.get("FLUSH_ONLY") == "1":
        rm = ReleaseManager(state, state_lock, guest_hunter=None)
        ok = True
        if os.path.exists(OUT_DIR):
            for d in os.listdir(OUT_DIR):
                p = os.path.join(OUT_DIR, d)
                if os.path.isdir(p):
                    state[d] = {
                        "dir": p, "srt": None, "jsonl": None, "start": None, "cnt": 0,
                        "last_stats": 0, "last_likes": 0, "last_pk": 0,
                        "lock": threading.Lock(), "active_flv": None, "pre_events": [],
                        "sd_cap": None,
                        "last_size": 0, "last_growth": 0, "proc": None, "chat_thread": None,
                        "uploaded": set(), "uploading": set(), "retired": set(),
                        "part_count": 0, "stopped": True,
                        "last_preview_ts": 0.0, "preview_running": False, "preview_slot": "A",
                    }
            for _ in range(4):
                pending = False
                for u in list(state.keys()):
                    for bp in collect_pending_bases(state[u]["dir"]):
                        if not rm.upload_stream_prefix(u, bp):
                            pending = True
                if not pending:
                    ok = True
                    break
                ok = False
                time.sleep(10)
        sys.exit(0 if ok else 1)

    guest_hunter: GuestHunter | None = None
    release_mgr: ReleaseManager | None = None
    start_global = time.time()
    last_snapshot_poll = 0.0
    last_disk_relief_ts = 0.0
    last_handled_snapshot_id = _get_latest_snapshot_run_id(0.0) or 0

    def _persist_guest_meta(u_dir: str, guest_of: str | None) -> None:
        if not guest_of:
            return
        try:
            with open(os.path.join(u_dir, ".guest_meta.json"), "w", encoding="utf-8") as mf:
                json.dump({"guest_of": guest_of}, mf)
        except Exception:
            pass

    def init_user_worker(u: str, guest_of: str | None = None) -> None:
        if stop_requested:
            return
        with state_lock:
            active_guests = sum(
                1 for h in list(state.keys())
                if guest_hunter and guest_hunter.get_host_target(h) and not state[h]["stopped"]
            )
            if u in state:
                st = state[u]
                _persist_guest_meta(st["dir"], guest_of)
                if st["stopped"] and not stop_requested:
                    if guest_of and active_guests >= MAX_CONCURRENT_GUESTS:
                        return
                    st["stopped"] = False
                    st["last_growth"] = time.time()
                    if not (st.get("chat_thread") and st["chat_thread"].is_alive()):
                        start_chat_thread(u, st, cookie_jar, sid, idc, is_global_stop)
                    if st["proc"] is None or st["proc"].poll() is not None:
                        st["proc"] = spawn_recorder_proc(u, st["dir"])
                return
            if guest_of and active_guests >= MAX_CONCURRENT_GUESTS:
                return
            u_dir = os.path.join(OUT_DIR, u)
            os.makedirs(u_dir, exist_ok=True)
            _persist_guest_meta(u_dir, guest_of)
            st = {
                "dir": u_dir,
                "srt": None,
                "jsonl": None,
                "start": None,
                "cnt": 0,
                "last_stats": 0.0,
                "last_likes": 0.0,
                "last_pk": 0.0,
                "lock": threading.Lock(),
                "active_flv": None,
                "pre_events": [],
                "sd_cap": None,
                "last_size": 0,
                "last_growth": time.time(),
                "proc": None,
                "chat_thread": None,
                "uploaded": set(),
                "uploading": set(),
                "retired": set(),
                "part_count": 0,
                "stopped": False,
                "last_preview_ts": 0.0,
                "preview_running": False,
                "preview_slot": "A",
            }
            state[u] = st
            if u not in users_list:
                users_list.append(u)
            start_chat_thread(u, st, cookie_jar, sid, idc, is_global_stop)
            st["proc"] = spawn_recorder_proc(u, u_dir)

    def on_guest_departed(host: str) -> None:
        with state_lock:
            st = state.get(host)
            if not st:
                return
            st["stopped"] = True
            proc = st.get("proc")
            active_f = st.get("active_flv")
        graceful_stop(proc, active_file=active_f)
        seal_and_detach_active(st)
        for bp in collect_pending_bases(st["dir"]):
            if release_mgr:
                release_mgr.async_upload_stream(host, bp)

    guest_hunter = GuestHunter(
        cookie_jar=cookie_jar,
        idc=idc,
        ms_token=ms_token,
        is_global_stop=is_global_stop,
        on_guest_detected=lambda host, target: init_user_worker(host, guest_of=target),
        on_guest_departed=on_guest_departed,
    )
    release_mgr = ReleaseManager(state, state_lock, guest_hunter=guest_hunter)

    initial_users = get_initial_users()
    for idx, u in enumerate(initial_users):
        if idx > 0:
            time.sleep(2.0)
        init_user_worker(u)

    guest_hunter.start()

    def tick_user(
        u: str,
        manual_snapshot_requested: bool = False,
        active_count: int = 1,
        disk_relief_target: str | None = None,
    ) -> None:
        with state_lock:
            st = state.get(u)
        if not st:
            return
        u_dir = st["dir"]
        if not st["stopped"] and (st["proc"] is None or st["proc"].poll() is not None) and not stop_requested:
            st["proc"] = spawn_recorder_proc(u, u_dir)

        proc_pid = st["proc"].pid if (st["proc"] and st["proc"].poll() is None) else None

        raw_files = []
        for suf in RAW_SUFFIXES:
            for f in glob.glob(os.path.join(u_dir, f"*{suf}")):
                if f not in st["retired"] and os.path.exists(f):
                    raw_files.append(f)

        if raw_files:
            latest_raw = max(raw_files, key=os.path.getmtime)
            cur_size = os.path.getsize(latest_raw)
            now_ts = time.time()
            free_disk = get_free_disk_bytes(OUT_DIR)

            if latest_raw != st["active_flv"]:
                prev_raw = seal_and_detach_active(st)
                if prev_raw and os.path.exists(prev_raw) and os.path.getsize(prev_raw) > MIN_VIDEO_BYTES:
                    prev_bp = strip_raw_suffix(prev_raw)
                    if prev_bp:
                        release_mgr.async_upload_stream(u, prev_bp)
                base_name = strip_raw_suffix(latest_raw)
                if base_name:
                    mtime = os.path.getmtime(latest_raw)
                    est_start = (mtime - 2.0) if (0 <= (now_ts - mtime) <= 20.0) else now_ts
                    # Only launch secondary SD sidecar if this is the sole active stream AND disk >= 7.5 GB
                    projected_active = active_count + (0 if st.get("active_flv") else 1)
                    sd_cap = None
                    if projected_active == 1 and free_disk >= MULTI_STREAM_SD_MIN_FREE_BYTES:
                        sd_cap = SDCapture(u, base_name + ".sd_raw", cookie_jar, idc, ms_token)
                    else:
                        print(
                            f"[governor:{u}] Skipping SD sidecar (live={projected_active}, free={free_disk/1e9:.1f}GB); "
                            "Origin + Audio active.",
                            flush=True,
                        )
                    with st["lock"]:
                        st["active_flv"] = latest_raw
                        st["last_size"] = cur_size
                        st["last_growth"] = now_ts
                        st["srt"] = base_name + ".srt"
                        st["jsonl"] = base_name + ".jsonl"
                        st["start"] = est_start
                        st["cnt"] = 0
                        st["last_preview_ts"] = now_ts
                        st["sd_cap"] = sd_cap
                        if not os.path.exists(st["srt"]):
                            with open(st["srt"], "w", encoding="utf-8") as f:
                                f.write("")
                        flush_pre_events(st)
                    if sd_cap is not None:
                        sd_cap.start()
            else:
                if cur_size > st["last_size"]:
                    st["last_size"] = cur_size
                    st["last_growth"] = now_ts

                still_open = _is_file_open_by_pid(proc_pid, latest_raw)
                idle_sec = now_ts - st["last_growth"]
                max_raw_cap = _effective_max_raw_bytes(active_count)
                needs_disk_relief = (disk_relief_target == u) or (
                    cur_size > MIN_VIDEO_BYTES and free_disk > 0 and free_disk < MIN_FREE_DISK_BYTES
                )

                if not still_open and cur_size > MIN_VIDEO_BYTES and idle_sec > 3:
                    finished_raw = seal_and_detach_active(st)
                    fin_bp = strip_raw_suffix(finished_raw) if finished_raw else None
                    if fin_bp:
                        release_mgr.async_upload_stream(u, fin_bp)
                    # Upstream -automatic_interval 1 sleeps 60s after a stream drop; restart worker immediately
                    # once the file is safely closed so mid-broadcast CDN reconnects lose ~5s instead of ~65s.
                    if not st["stopped"] and not stop_requested:
                        other_raw = [
                            f for suf in RAW_SUFFIXES
                            for f in glob.glob(os.path.join(u_dir, f"*{suf}"))
                            if f not in st["retired"] and os.path.exists(f)
                        ]
                        if not other_raw:
                            print(
                                f"[main:{u}] Stream file closed; restarting worker immediately to avoid 60s reconnect gap.",
                                flush=True,
                            )
                            graceful_stop(st["proc"], active_file=None, wait_sec=3)
                            st["proc"] = spawn_recorder_proc(u, u_dir)
                elif (
                    cur_size >= max_raw_cap
                    or needs_disk_relief
                    or (cur_size > MIN_VIDEO_BYTES and idle_sec > STALL_TIMEOUT_SEC)
                ):
                    print(
                        f"[main:{u}] Triggering safety flush (raw_mb={cur_size/1e6:.1f}, cap_mb={max_raw_cap/1e6:.0f}, "
                        f"live={active_count}, free_gb={free_disk/1e9:.1f}, idle={idle_sec:.0f}s)",
                        flush=True,
                    )
                    graceful_stop(st["proc"], active_file=latest_raw)
                    finished_raw = seal_and_detach_active(st)
                    fin_bp = strip_raw_suffix(finished_raw) if finished_raw else None
                    if fin_bp:
                        release_mgr.async_upload_stream(u, fin_bp)
                    if not st["stopped"] and not stop_requested:
                        st["proc"] = spawn_recorder_proc(u, u_dir)
                elif still_open and cur_size >= PREVIEW_MIN_STREAM_BYTES and not st.get("preview_running"):
                    since_prev = now_ts - st.get("last_preview_ts", now_ts)
                    if (
                        manual_snapshot_requested
                        and since_prev >= PREVIEW_COOLDOWN_SEC
                        and free_disk >= PREVIEW_MIN_FREE_DISK_BYTES
                    ):
                        release_mgr.async_live_preview(u, latest_raw, reason="on-demand")
                    elif (
                        active_count == 1
                        and since_prev >= PREVIEW_INTERVAL_SEC
                        and free_disk >= MULTI_STREAM_PREVIEW_MIN_FREE_BYTES
                    ):
                        release_mgr.async_live_preview(u, latest_raw, reason="auto-45m")

        now_ts = time.time()
        for bp in collect_pending_bases(u_dir):
            raw_f = find_raw_file(bp)
            mp4_f = bp + ".mp4"
            if raw_f and raw_f == st.get("active_flv"):
                continue
            if raw_f and os.path.exists(raw_f):
                if _is_file_open_by_pid(proc_pid, raw_f) or (now_ts - os.path.getmtime(raw_f)) < 10:
                    continue
            elif os.path.exists(mp4_f):
                if _is_file_open_by_pid(proc_pid, mp4_f) or (now_ts - os.path.getmtime(mp4_f)) < 6:
                    continue
            release_mgr.async_upload_stream(u, bp)

    max_sec = get_max_seconds()
    try:
        run_hours_val = float(os.environ.get("RUN_HOURS", "5"))
    except Exception:
        run_hours_val = 5.0
    successor_dispatched = False
    print(
        f"[main] Started Smart Multi-Stream zero-gap recorder for {users_list} "
        f"(slot={os.environ.get('RUN_SLOT', 'A')}, max {max_sec}s)",
        flush=True,
    )

    while (time.time() - start_global) < max_sec and not stop_requested:
        elapsed_global = time.time() - start_global
        if (
            not successor_dispatched
            and run_hours_val >= 4.7
            and (max_sec - elapsed_global) <= HANDOFF_LEAD_SEC
        ):
            successor_dispatched = True
            threading.Thread(target=_dispatch_overlap_successor, daemon=True, name="handoff-dispatch").start()

        with state_lock:
            cur_users = list(users_list)
            active_sizes: dict[str, int] = {}
            for x in cur_users:
                af = (state.get(x) or {}).get("active_flv")
                if af and os.path.exists(af):
                    try:
                        active_sizes[x] = os.path.getsize(af)
                    except Exception:
                        active_sizes[x] = 0

        active_count = len(active_sizes)
        free_disk = get_free_disk_bytes(OUT_DIR)

        # Smart Governor: automatically shed SD sidecars whenever 2+ streams are live or disk < 7.5 GB
        if active_count >= 2 or (free_disk > 0 and free_disk < MULTI_STREAM_SD_MIN_FREE_BYTES):
            _shed_running_sd_sidecars(cur_users, f"live={active_count}, free={free_disk/1e9:.1f}GB")

        # Smart Governor: surgical largest-first disk relief (flush ONLY the biggest active stream if disk < 5.5 GB)
        disk_relief_target = None
        now_loop = time.time()
        if (
            active_sizes
            and free_disk > 0
            and free_disk < DISK_RELIEF_THRESHOLD_BYTES
            and (now_loop - last_disk_relief_ts) >= DISK_RELIEF_COOLDOWN_SEC
        ):
            biggest_u = max(active_sizes, key=active_sizes.get)
            if active_sizes[biggest_u] >= 150_000_000:
                disk_relief_target = biggest_u
                last_disk_relief_ts = now_loop
                print(
                    f"[governor] Disk low ({free_disk/1e9:.1f}GB) -> surgical flush on largest stream @{biggest_u} "
                    f"({active_sizes[biggest_u]/1e6:.0f} MB); other streams uninterrupted.",
                    flush=True,
                )

        manual_snap = False
        if active_count > 0 and (now_loop - last_snapshot_poll) >= SNAPSHOT_POLL_INTERVAL_SEC:
            last_snapshot_poll = now_loop
            latest_snap_id = _get_latest_snapshot_run_id(start_global)
            if latest_snap_id and latest_snap_id > last_handled_snapshot_id:
                last_handled_snapshot_id = latest_snap_id
                manual_snap = True
                print(f"[main] Detected on-demand snapshot request (run_id={latest_snap_id})", flush=True)

        for u in cur_users:
            try:
                tick_user(
                    u,
                    manual_snapshot_requested=manual_snap,
                    active_count=active_count,
                    disk_relief_target=disk_relief_target,
                )
            except Exception:
                traceback.print_exc()
        time.sleep(2)

    stop_requested = True
    with state_lock:
        all_users = list(state.keys())
    for u in all_users:
        state[u]["stopped"] = True
        graceful_stop(state[u]["proc"], active_file=state[u].get("active_flv"))
        seal_and_detach_active(state[u])

    release_mgr.join_all(timeout_per_thread=900)

    for _ in range(2):
        pending = False
        for u in all_users:
            for bp in collect_pending_bases(state[u]["dir"]):
                if not release_mgr.upload_stream_prefix(u, bp):
                    pending = True
        if not pending:
            break
        time.sleep(8)


if __name__ == "__main__":
    main()
