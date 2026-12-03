import glob
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback

from recorder.chat_client import start_chat_thread
from recorder.config import (
    MAX_CONCURRENT_GUESTS,
    MIN_VIDEO_BYTES,
    OUT_DIR,
    SPLIT_SIZE_BYTES,
    STALL_TIMEOUT_SEC,
    get_cookie_bundle,
    get_initial_users,
    get_max_seconds,
    write_upstream_cookies_json,
)
from recorder.guest_hunter import GuestHunter
from recorder.media import RAW_SUFFIXES, find_raw_file, is_raw_stream_file, strip_raw_suffix
from recorder.release_manager import ReleaseManager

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


def spawn_recorder_proc(u: str, u_dir: str) -> subprocess.Popen:
    cmd = [
        os.path.expanduser("~/.local/bin/uv"), "run", "python", "src/main.py",
        "-user", u, "-mode", "automatic", "-automatic_interval", "1",
        "-no-update-check", "-output", u_dir,
    ]
    clean_env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "TIKTOK_COOKIES")}
    return subprocess.Popen(cmd, cwd="tiktok-live-recorder", env=clean_env, start_new_session=True)


def graceful_stop(proc: subprocess.Popen | None, wait_sec: int = 20) -> None:
    if not proc or proc.poll() is not None:
        return
    for sig, tmo in ((signal.SIGINT, wait_sec), (signal.SIGTERM, 8), (signal.SIGKILL, 3)):
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except Exception:
            try:
                proc.terminate()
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
        if finished:
            st["retired"].add(finished)
        st["srt"] = None
        st["jsonl"] = None
        st["start"] = None
        st["active_flv"] = None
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
        if (
            not is_raw_stream_file(mp4)
            and not mp4.endswith(".part.mp4")
            and os.path.exists(mp4)
            and os.path.getsize(mp4) > MIN_VIDEO_BYTES
        ):
            bases.add(mp4[:-4])
    return sorted(bases)


def main() -> None:
    global stop_requested
    os.makedirs(OUT_DIR, exist_ok=True)
    cookie_jar, sid, idc, ms_token = get_cookie_bundle()
    write_upstream_cookies_json(sid, idc)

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
                        "lock": threading.Lock(), "active_flv": None,
                        "last_size": 0, "last_growth": 0, "proc": None, "chat_thread": None,
                        "uploaded": set(), "uploading": set(), "retired": set(),
                        "part_count": 0, "stopped": True,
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
                "last_size": 0,
                "last_growth": time.time(),
                "proc": None,
                "chat_thread": None,
                "uploaded": set(),
                "uploading": set(),
                "retired": set(),
                "part_count": 0,
                "stopped": False,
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
        graceful_stop(proc)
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

    for u in get_initial_users():
        init_user_worker(u)

    guest_hunter.start()

    def tick_user(u: str) -> None:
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
            if latest_raw != st["active_flv"]:
                prev_raw = seal_and_detach_active(st)
                if prev_raw and os.path.exists(prev_raw) and os.path.getsize(prev_raw) > MIN_VIDEO_BYTES:
                    prev_bp = strip_raw_suffix(prev_raw)
                    if prev_bp:
                        release_mgr.async_upload_stream(u, prev_bp)
                base_name = strip_raw_suffix(latest_raw)
                if base_name:
                    with st["lock"]:
                        st["active_flv"] = latest_raw
                        st["last_size"] = cur_size
                        st["last_growth"] = time.time()
                        st["srt"] = base_name + ".srt"
                        st["jsonl"] = base_name + ".jsonl"
                        st["start"] = time.time()
                        st["cnt"] = 0
                        if not os.path.exists(st["srt"]):
                            with open(st["srt"], "w", encoding="utf-8") as f:
                                f.write("")
            else:
                if cur_size > st["last_size"]:
                    st["last_size"] = cur_size
                    st["last_growth"] = time.time()

                still_open = _is_file_open_by_pid(proc_pid, latest_raw)
                idle_sec = time.time() - st["last_growth"]

                if not still_open and cur_size > MIN_VIDEO_BYTES and idle_sec > 6:
                    finished_raw = seal_and_detach_active(st)
                    fin_bp = strip_raw_suffix(finished_raw) if finished_raw else None
                    if fin_bp:
                        release_mgr.async_upload_stream(u, fin_bp)
                elif cur_size >= SPLIT_SIZE_BYTES or (cur_size > MIN_VIDEO_BYTES and idle_sec > STALL_TIMEOUT_SEC):
                    graceful_stop(st["proc"])
                    finished_raw = seal_and_detach_active(st)
                    fin_bp = strip_raw_suffix(finished_raw) if finished_raw else None
                    if fin_bp:
                        release_mgr.async_upload_stream(u, fin_bp)
                    if not st["stopped"] and not stop_requested:
                        st["proc"] = spawn_recorder_proc(u, u_dir)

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

    start_global = time.time()
    max_sec = get_max_seconds()
    print(f"[main] Started modular recorder for {users_list} (max {max_sec}s)", flush=True)

    while (time.time() - start_global) < max_sec and not stop_requested:
        with state_lock:
            cur_users = list(users_list)
        for u in cur_users:
            try:
                tick_user(u)
            except Exception:
                traceback.print_exc()
        time.sleep(5)

    stop_requested = True
    with state_lock:
        all_users = list(state.keys())
    for u in all_users:
        state[u]["stopped"] = True
        graceful_stop(state[u]["proc"])
        seal_and_detach_active(state[u])

    release_mgr.join_all(timeout_per_thread=600)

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
