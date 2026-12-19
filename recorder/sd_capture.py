import json
import os
import re
import subprocess
import threading
import time

from recorder.config import MIN_FREE_DISK_BYTES
from recorder.media import get_free_disk_bytes

SD_PRIORITY = ("sd1", "sd2", "sd", "ld", "md")
ORIGIN_PRIORITY = ("origin", "or4", "uhd_60", "hd_60", "hd")
MAX_SD_BYTES = 1_500_000_000


def _extract_sd_stream_url(room_obj: dict) -> tuple[str | None, bool]:
    """Return (sd_url, is_hls) distinct from Origin and never audio-only (ao)."""
    if not isinstance(room_obj, dict):
        return None, False

    stream_data_str = (
        ((room_obj.get("streamData") or {}).get("pull_data") or {}).get("stream_data")
        or (((room_obj.get("stream_url") or {}).get("live_core_sdk_data") or {}).get("pull_data") or {}).get("stream_data")
        or (((room_obj.get("live_core_sdk_data") or {}).get("pull_data") or {}).get("stream_data"))
    )
    origin_urls: set[str] = set()
    stream_url_obj = room_obj.get("stream_url") or {}
    if isinstance(stream_url_obj, dict):
        flv_pull_pre = stream_url_obj.get("flv_pull_url") or {}
        if isinstance(flv_pull_pre, dict):
            for ok in ("FULL_HD1", "HD1", "ORIGIN", "origin", "full_hd1"):
                if flv_pull_pre.get(ok):
                    origin_urls.add(str(flv_pull_pre[ok]))
        hls_pull_pre = stream_url_obj.get("hls_pull_url_map") or {}
        if isinstance(hls_pull_pre, dict):
            for ok in ("FULL_HD1", "HD1", "ORIGIN", "origin", "full_hd1"):
                if hls_pull_pre.get(ok):
                    origin_urls.add(str(hls_pull_pre[ok]))

    if isinstance(stream_data_str, str) and stream_data_str.strip():
        try:
            parsed = json.loads(stream_data_str)
            qmap = parsed.get("data") if isinstance(parsed, dict) else None
            if isinstance(qmap, dict):
                for oq in ORIGIN_PRIORITY:
                    main = (qmap.get(oq) or {}).get("main") or {}
                    for k in ("flv", "hls"):
                        if main.get(k):
                            origin_urls.add(str(main[k]))
                for sq in SD_PRIORITY:
                    if sq == "ao" or sq not in qmap:
                        continue
                    main = (qmap.get(sq) or {}).get("main") or {}
                    flv_u = main.get("flv")
                    if flv_u and str(flv_u) not in origin_urls:
                        return str(flv_u), False
                    hls_u = main.get("hls")
                    if hls_u and str(hls_u) not in origin_urls:
                        return str(hls_u), True
        except Exception:
            pass

    if isinstance(stream_url_obj, dict):
        flv_pull = stream_url_obj.get("flv_pull_url") or {}
        if isinstance(flv_pull, dict):
            for k in ("SD1", "SD2", "LD", "sd1", "sd2", "sd", "ld"):
                u = flv_pull.get(k)
                if u and str(u) not in origin_urls:
                    return str(u), False
        hls_pull = stream_url_obj.get("hls_pull_url_map") or {}
        if isinstance(hls_pull, dict):
            for k in ("SD1", "SD2", "LD", "sd1", "sd2", "sd", "ld"):
                u = hls_pull.get(k)
                if u and str(u) not in origin_urls:
                    return str(u), True
    return None, False


class SDCapture:
    """Non-blocking, zero-CPU secondary SD/LD stream recorder; never interferes with Origin."""

    def __init__(
        self,
        username: str,
        out_raw_path: str,
        cookie_jar: dict[str, str],
        idc: str,
        ms_token: str,
    ):
        self.username = username
        self.out_raw_path = out_raw_path
        self.cookie_jar = cookie_jar
        self.idc = idc
        self.ms_token = ms_token
        self.stop_event = threading.Event()
        self.start_ts: float | None = None
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"sd-{self.username}")
        self._thread.start()

    def stop(self, wait_sec: float = 4.0) -> None:
        self.stop_event.set()
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=min(wait_sec, 3.0))
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=wait_sec)

    def _fetch_sd_url_once(self, use_cookies: bool = True) -> tuple[str | None, bool]:
        try:
            from curl_cffi import requests as cf_requests
        except Exception:
            return None, False
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": f"https://www.tiktok.com/@{self.username}/live",
        }
        base_params = {
            "aid": "1988",
            "app_name": "tiktok_web",
            "device_platform": "web_pc",
        }
        if use_cookies and self.cookie_jar:
            headers["x-tt-target-idc"] = self.idc
            if self.ms_token:
                base_params["msToken"] = self.ms_token

        room_id = ""
        try:
            with cf_requests.Session(
                impersonate="chrome",
                headers=headers,
                cookies=self.cookie_jar if use_cookies else {},
                timeout=15,
            ) as sess:
                # 1) Primary web room endpoint
                try:
                    p1 = dict(base_params, sourceType="54", uniqueId=self.username)
                    r = sess.get("https://www.tiktok.com/api-live/user/room/", params=p1)
                    if r.status_code == 200 and r.content:
                        data = r.json().get("data") or {}
                        live_room = data.get("liveRoom") or {}
                        room_id = str(
                            live_room.get("roomId")
                            or (data.get("user") or {}).get("roomId")
                            or ""
                        ).strip()
                        if live_room.get("status") == 2:
                            u, is_hls = _extract_sd_stream_url(live_room)
                            if u:
                                return u, is_hls
                except Exception:
                    pass

                # 2) Fallback: resolve roomId from live page HTML if api-live omitted it
                if not room_id or room_id == "0":
                    try:
                        hp = sess.get(f"https://www.tiktok.com/@{self.username}/live")
                        if hp.status_code == 200 and hp.text:
                            m = re.search(r'"roomId":"(\d{6,})"', hp.text)
                            if not m:
                                m = re.search(r'room_id=(\d{6,})', hp.text)
                            if m:
                                room_id = m.group(1)
                    except Exception:
                        pass

                # 3) Fallback: webcast/room/info exposes flv_pull_url & full live_core_sdk_data
                if room_id and room_id != "0" and room_id.isdigit():
                    try:
                        p2 = dict(base_params, room_id=room_id)
                        rr = sess.get("https://webcast.tiktok.com/webcast/room/info/", params=p2)
                        if rr.status_code == 200 and rr.content:
                            room_data = rr.json().get("data")
                            if isinstance(room_data, dict):
                                u, is_hls = _extract_sd_stream_url(room_data)
                                if u:
                                    return u, is_hls
                    except Exception:
                        pass
        except Exception:
            return None, False
        return None, False

    def _fetch_sd_url(self) -> tuple[str | None, bool]:
        # Try anonymous first if cookies may be stale, then cookies as fallback
        sd_url, is_hls = self._fetch_sd_url_once(use_cookies=False)
        if sd_url or self.stop_event.is_set():
            return sd_url, is_hls
        if self.cookie_jar:
            sd_url, is_hls = self._fetch_sd_url_once(use_cookies=True)
            if sd_url or self.stop_event.is_set():
                return sd_url, is_hls
        # One short retry after 5s in case stream metadata was still warming up
        for _ in range(5):
            if self.stop_event.is_set():
                return None, False
            time.sleep(1)
        return self._fetch_sd_url_once(use_cookies=False)

    def _run(self) -> None:
        if self.stop_event.is_set():
            return
        sd_url, is_hls = self._fetch_sd_url()
        if not sd_url or self.stop_event.is_set():
            print(f"[sd:{self.username}] No distinct SD/LD stream URL available; Origin+Audio only.", flush=True)
            return

        print(f"[sd:{self.username}] Starting zero-CPU SD sidecar ({'HLS' if is_hls else 'FLV'}).", flush=True)
        try:
            if is_hls:
                cmd = [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-rw_timeout", "15000000",
                    "-headers", "Referer: https://www.tiktok.com/\r\n",
                    "-i", sd_url,
                    "-c", "copy", "-f", "mpegts",
                    self.out_raw_path,
                ]
                self.start_ts = time.time()
                self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                while not self.stop_event.is_set() and self._proc.poll() is None:
                    if os.path.exists(self.out_raw_path) and os.path.getsize(self.out_raw_path) >= MAX_SD_BYTES:
                        break
                    if get_free_disk_bytes(os.path.dirname(self.out_raw_path) or ".") < MIN_FREE_DISK_BYTES:
                        break
                    time.sleep(2)
                if self._proc.poll() is None:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=4)
                    except Exception:
                        self._proc.kill()
            else:
                from curl_cffi import requests as cf_requests
                headers = {"Referer": "https://www.tiktok.com/", "Origin": "https://www.tiktok.com"}
                written = 0
                last_disk_check = time.time()
                with cf_requests.Session(impersonate="chrome", headers=headers, cookies=self.cookie_jar, timeout=30) as sess:
                    resp = sess.get(sd_url, stream=True)
                    if resp.status_code != 200:
                        return
                    with open(self.out_raw_path, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=65536):
                            if self.stop_event.is_set():
                                break
                            if not chunk:
                                continue
                            if self.start_ts is None:
                                self.start_ts = time.time()
                            f.write(chunk)
                            written += len(chunk)
                            if written >= MAX_SD_BYTES:
                                break
                            now = time.time()
                            if now - last_disk_check >= 30:
                                last_disk_check = now
                                if get_free_disk_bytes(os.path.dirname(self.out_raw_path) or ".") < MIN_FREE_DISK_BYTES:
                                    break
        except Exception as exc:
            print(f"[sd:{self.username}] Sidecar ended ({type(exc).__name__}); Origin unaffected.", flush=True)
