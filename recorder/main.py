import glob
import os
import signal
import subprocess
import sys
import threading
import time
import traceback

from recorder.chat_client import disconnect_chat, start_chat_thread
from recorder.config import (
    CORE_TARGET,
    MAX_ACTIVE_GUESTS,
    MAX_SECONDS,
    MIN_VIDEO_BYTES,
    OUT_DIR,
    SPLIT_SIZE_BYTES,
    STALL_SECONDS,
    get_initial_users,
    write_upstream_cookies,
)
from recorder.guest_hunter import start_guest_hunter_thread
from recorder.release_manager import upload_stream_prefix

os.makedirs(OUT_DIR, exist_ok=True)
write_upstream_cookies()

USERS: list[str] = get_initial_users()
state: dict[str, dict] = {}
session_tags: dict[str, str] = {}
guest_host_label: dict[str, str] = {}
guest_miss_count: dict[str, int] = {}
radar_stats: dict = {
    "cookie_checked": False,
    "cookie_ok": False,
    "target_uid": "",
    "circle_size": 0,
    "scans": 0,
    "valid_scans": 0,
    "rooms": 0,
    "guests": 0,
    "last_err": "",
}

state_lock = threading.Lock()
upload_lock = threading.Lock()
upload_threads: list[threading.Thread] = []
stop_requested = False


def _handle_sig(signum, frame) -> None:
    global stop_requested
    stop_requested = True


signal.signal(signal.SIGTERM, _handle_sig)
signal.signal(signal.SIGINT, _handle_sig)


def is_stopping() -> bool:
    return stop_requested


def spawn_recorder_proc(u: str, u_dir: str) -> subprocess.Popen:
    cmd = [
        os.path.expanduser("~/.local/bin/uv"),
        "run",
        "python",
        "src/main.py",
        "-user",
        u,
        "-mode",
        "automatic",
        "-automatic_interval",
        "1",
        "-output",
        u_dir,
    ]
    clean_env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "TIKTOK_COOKIES")}
    return subprocess.Popen(cmd, cwd="tiktok-live-recorder", env=clean_env, start_new_session=True)


def graceful_stop(proc: subprocess.Popen | None, wait_sec: int = 15) -> None:
    if not proc or proc.poll() is not None:
        return
    for sig, tmo in ((signal.SIGINT, wait_sec), (signal.SIGTERM, 6), (signal.SIGKILL, 3)):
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
        prev_flv = st.get("active_flv")
        if prev_flv:
            st["retired"].add(prev_flv)
        st["srt"] = None
        st["jsonl"] = None
        st["start"] = None
        st["active_flv"] = None
        return prev_flv


def is_recording_now(st: dict | None) -> bool:
    if not st:
        return False
    f = st.get("active_flv")
    try:
        return bool(f and os.path.exists(f) and (time.time() - st["last_growth"] < STALL_SECONDS))
    except Exception:
        return False


def _upload_worker(u: str, base_prefix: str) -> None:
    st = state[u]
    clean_base = os.path.basename(base_prefix).replace(f"TK_{u}_", "stream_").replace(u, "stream")
    clean_prefix = os.path.join(st["dir"], clean_base)
    try:
        upload_stream_prefix(
            u=u,
            base_prefix=base_prefix,
            st=st,
            session_tags=session_tags,
            guest_host_label=guest_host_label,
            radar_stats=radar_stats,
            state_lock=state_lock,
            upload_lock=upload_lock,
        )
    except Exception:
        traceback.print_exc()
    finally:
        with state_lock:
            st["uploading"].discard(base_prefix)
            st["uploading"].discard(clean_prefix)


def async_upload_stream(u: str, base_prefix: str) -> None:
    st = state[u]
    clean_base = os.path.basename(base_prefix).replace(f"TK_{u}_", "stream_").replace(u, "stream")
    clean_prefix = os.path.join(st["dir"], clean_base)
    with state_lock:
        if (
            base_prefix in st["uploaded"]
            or clean_prefix in st["uploaded"]
            or base_prefix in st["uploading"]
            or clean_prefix in st["uploading"]
        ):
            return
        st["uploading"].add(base_prefix)
        st["uploading"].add(clean_prefix)
        # Prune finished threads
        upload_threads[:] = [t for t in upload_threads if t.is_alive()]
        t = threading.Thread(target=_upload_worker, args=(u, base_prefix), name=f"up-{u}", daemon=False)
        upload_threads.append(t)
    t.start()


def init_user_worker(u: str, guest_of: str | None = None) -> None:
    if stop_requested:
        return
    with state_lock:
        active_guests_now = sum(
            1 for h in guest_host_label if h in state and not state[h]["stopped"]
        )
        if u in state:
            guest_miss_count[u] = 0
            if guest_of:
                guest_host_label[u] = guest_of
            st = state[u]
            if st["stopped"] and not stop_requested:
                if guest_of and active_guests_now >= MAX_ACTIVE_GUESTS:
                    return
                st["stopped"] = False
                st["last_growth"] = time.time()
                if not (st.get("chat_thread") and st["chat_thread"].is_alive()):
                    start_chat_thread(u, st, is_stopping)
                if st["proc"] is None or st["proc"].poll() is not None:
                    st["proc"] = spawn_recorder_proc(u, st["dir"])
                print(f"[worker] Re-activated recording for @{u}")
            return

        if guest_of and active_guests_now >= MAX_ACTIVE_GUESTS:
            return
        u_dir = os.path.join(OUT_DIR, u)
        os.makedirs(u_dir, exist_ok=True)
        if guest_of:
            guest_host_label[u] = guest_of
            guest_miss_count[u] = 0
            radar_stats["guests"] += 1
        st = {
            "dir": u_dir,
            "srt": None,
            "jsonl": None,
            "start": None,
            "cnt": 0,
            "last_stats": 0,
            "last_likes": 0,
            "last_pk": 0,
            "lock": threading.Lock(),
            "active_flv": None,
            "last_size": 0,
            "last_growth": time.time(),
            "proc": None,
            "chat_thread": None,
            "chat_loop": None,
            "chat_client": None,
            "uploaded": set(),
            "uploading": set(),
            "retired": set(),
            "stopped": False,
        }
        state[u] = st
        if u not in USERS:
            USERS.append(u)
    start_chat_thread(u, st, is_stopping)
    st["proc"] = spawn_recorder_proc(u, u_dir)
    print(f"[worker] Started monitoring @{u}" + (f" (guest host for {guest_of})" if guest_of else ""))


def stop_and_upload_guest(u: str) -> None:
    """Stop guest host cleanly upon f_oody7 departure and immediately upload all recorded video."""
    st = state.get(u)
    if not st or st["stopped"]:
        return
    print(f"[radar] {CORE_TARGET} left @{u}; stopping and uploading immediately...")
    st["stopped"] = True
    graceful_stop(st["proc"])
    disconnect_chat(st)
    seal_and_detach_active(st)
    u_dir = st["dir"]
    bases: set[str] = set()
    for raw in glob.glob(os.path.join(u_dir, "*_flv.mp4")):
        if os.path.exists(raw) and os.path.getsize(raw) >= MIN_VIDEO_BYTES:
            bases.add(raw[:-8])
    for mp4 in glob.glob(os.path.join(u_dir, "*.mp4")):
        if not mp4.endswith("_flv.mp4") and not mp4.endswith(".part.mp4") and os.path.getsize(mp4) >= MIN_VIDEO_BYTES:
            bases.add(mp4[:-4])
    for bp in sorted(bases):
        async_upload_stream(u, bp)


def tick_user(u: str) -> None:
    st = state[u]
    u_dir = st["dir"]

    if not st["stopped"] and (st["proc"] is None or st["proc"].poll() is not None) and not stop_requested:
        st["proc"] = spawn_recorder_proc(u, u_dir)

    # 1) Immediately handle raw FLVs marked .ready by patched VideoManagement
    for marker in glob.glob(os.path.join(u_dir, "*_flv.mp4.ready")):
        raw_flv = marker[:-6]
        try:
            os.remove(marker)
        except Exception:
            pass
        if raw_flv == st.get("active_flv"):
            seal_and_detach_active(st)
        else:
            with st["lock"]:
                st["retired"].add(raw_flv)
        if os.path.exists(raw_flv) and os.path.getsize(raw_flv) >= MIN_VIDEO_BYTES:
            async_upload_stream(u, raw_flv[:-8])

    # 2) Track active FLV growth & 1.85 GB rotation / 180s stall
    flvs = [
        f
        for f in glob.glob(os.path.join(u_dir, "*_flv.mp4"))
        if f not in st["retired"] and os.path.exists(f)
    ]
    if flvs:
        latest_flv = max(flvs, key=os.path.getmtime)
        cur_size = os.path.getsize(latest_flv)
        if latest_flv != st["active_flv"]:
            prev_flv = seal_and_detach_active(st)
            if prev_flv and os.path.exists(prev_flv) and os.path.getsize(prev_flv) >= MIN_VIDEO_BYTES:
                async_upload_stream(u, prev_flv[:-8])
            with st["lock"]:
                st["active_flv"] = latest_flv
                st["last_size"] = cur_size
                st["last_growth"] = time.time()
                base_name = latest_flv[:-8]
                st["srt"] = base_name + ".srt"
                st["jsonl"] = base_name + ".jsonl"
                st["start"] = time.time()
                st["cnt"] = 0
                if not os.path.exists(st["srt"]):
                    with open(st["srt"], "w", encoding="utf-8") as f:
                        f.write("")
                if not os.path.exists(st["jsonl"]):
                    with open(st["jsonl"], "w", encoding="utf-8") as f:
                        f.write("")
        else:
            if cur_size > st["last_size"]:
                st["last_size"] = cur_size
                st["last_growth"] = time.time()
            if cur_size >= SPLIT_SIZE_BYTES or (
                cur_size >= MIN_VIDEO_BYTES and (time.time() - st["last_growth"] > STALL_SECONDS)
            ):
                finished_flv = st["active_flv"]
                base_prefix = finished_flv[:-8]
                graceful_stop(st["proc"])
                seal_and_detach_active(st)
                async_upload_stream(u, base_prefix)

    # 3) Pick up any orphaned non-active MP4s
    for mp4 in glob.glob(os.path.join(u_dir, "*.mp4")):
        if mp4.endswith("_flv.mp4") or mp4.endswith(".part.mp4"):
            continue
        if not os.path.exists(mp4) or os.path.getsize(mp4) < MIN_VIDEO_BYTES:
            continue
        if time.time() - os.path.getmtime(mp4) > 4:
            bp = mp4[:-4]
            if st.get("active_flv") == bp + "_flv.mp4":
                seal_and_detach_active(st)
            async_upload_stream(u, bp)


def final_flush(rounds: int = 4) -> bool:
    for _ in range(rounds):
        pending = False
        for u in list(state.keys()):
            st = state[u]
            seal_and_detach_active(st)
            u_dir = st["dir"]
            bases: set[str] = set()
            for raw in glob.glob(os.path.join(u_dir, "*_flv.mp4")):
                if os.path.exists(raw) and os.path.getsize(raw) >= MIN_VIDEO_BYTES:
                    bases.add(raw[:-8])
            for mp4 in glob.glob(os.path.join(u_dir, "*.mp4")):
                if not mp4.endswith("_flv.mp4") and not mp4.endswith(".part.mp4") and os.path.getsize(mp4) >= MIN_VIDEO_BYTES:
                    bases.add(mp4[:-4])
            for bp in sorted(bases):
                ok = upload_stream_prefix(
                    u=u,
                    base_prefix=bp,
                    st=st,
                    session_tags=session_tags,
                    guest_host_label=guest_host_label,
                    radar_stats=radar_stats,
                    state_lock=state_lock,
                    upload_lock=upload_lock,
                )
                if not ok:
                    pending = True
        if not pending:
            return True
        time.sleep(10)
    return False


def main() -> None:
    global stop_requested

    if os.environ.get("FLUSH_ONLY") == "1":
        ok = True
        if os.path.exists(OUT_DIR):
            for d in os.listdir(OUT_DIR):
                p = os.path.join(OUT_DIR, d)
                if os.path.isdir(p):
                    state[d] = {
                        "dir": p, "srt": None, "jsonl": None, "start": None, "cnt": 0,
                        "last_stats": 0, "last_likes": 0, "last_pk": 0,
                        "lock": threading.Lock(), "active_flv": None, "last_size": 0,
                        "last_growth": 0, "proc": None, "chat_thread": None,
                        "chat_loop": None, "chat_client": None,
                        "uploaded": set(), "uploading": set(), "retired": set(), "stopped": True,
                    }
            ok = final_flush(rounds=4)
        sys.exit(0 if ok else 1)

    for u in list(USERS):
        init_user_worker(u)

    extra_host = os.environ.get("EXTRA_HOST", "").strip().lstrip("@").lower()
    start_guest_hunter_thread(
        radar_stats=radar_stats,
        guest_host_label=guest_host_label,
        guest_miss_count=guest_miss_count,
        on_guest_found=lambda host, target: init_user_worker(host, guest_of=target),
        on_guest_left=stop_and_upload_guest,
        is_core_live_fn=lambda: is_recording_now(state.get(CORE_TARGET)),
        is_stopping_fn=is_stopping,
        extra_host=extra_host,
    )

    start_global = time.time()
    while time.time() - start_global < MAX_SECONDS and not stop_requested:
        for u in list(USERS):
            try:
                tick_user(u)
            except Exception:
                traceback.print_exc()
        time.sleep(5)

    stop_requested = True
    for u in list(USERS):
        st = state[u]
        st["stopped"] = True
        graceful_stop(st["proc"])
        disconnect_chat(st)
        seal_and_detach_active(st)

    for t in list(upload_threads):
        if t.is_alive():
            t.join(timeout=600)

    final_flush(rounds=2)


if __name__ == "__main__":
    main()
