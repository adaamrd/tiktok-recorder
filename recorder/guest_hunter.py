import json
import re
import threading
import time

from recorder.config import (
    COOKIE_JAR,
    CORE_TARGET,
    IDC,
    KNOWN_CIRCLE_PATH,
    MS_TOKEN,
)

LINKMIC_KEYS = (
    "link_mic",
    "linker_detail",
    "multi_live",
    "social_interaction",
    "battle_info",
    "link_user_list",
    "linked_user_list",
    "audience_id_list",
    "channel_info",
    "multi_guest_info",
)

HOST_RE = re.compile(r"^[a-z0-9._]{2,35}$")


def load_known_circle() -> dict:
    data = {"target": CORE_TARGET, "target_user_id": "", "hosts": []}
    try:
        if KNOWN_CIRCLE_PATH.exists():
            loaded = json.loads(KNOWN_CIRCLE_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data["target_user_id"] = str(loaded.get("target_user_id") or "").strip()
                hosts = loaded.get("hosts") or []
                data["hosts"] = [
                    str(h).strip().lstrip("@").lower()
                    for h in hosts
                    if HOST_RE.fullmatch(str(h).strip().lstrip("@").lower())
                    and str(h).strip().lstrip("@").lower() != CORE_TARGET
                ]
    except Exception:
        pass
    return data


def _extract_linkmic_blobs(room: dict) -> list:
    """Extract ONLY genuine LinkMic / multi-guest structures (never recommend_reason or chat/title)."""
    blobs = []
    if not isinstance(room, dict):
        return blobs
    for k in LINKMIC_KEYS:
        v = room.get(k)
        if v:
            blobs.append(v)
    return blobs


def _blob_contains_target(blobs: list, target_uid: str) -> bool:
    if not blobs:
        return False
    dump_str = " ".join(json.dumps(b, ensure_ascii=False).lower() for b in blobs if b)
    tokens = set(re.findall(r"[a-z0-9._]+", dump_str))
    if CORE_TARGET in tokens:
        return True
    if target_uid and target_uid in tokens:
        return True
    return False


def _resolve_target_uid(sess, cached_uid: str) -> str:
    if cached_uid and cached_uid.isdigit():
        return cached_uid
    # Endpoint 1: Live room lookup for uniqueId
    try:
        params = {"aid": "1988", "sourceType": "54", "uniqueId": CORE_TARGET}
        if MS_TOKEN:
            params["msToken"] = MS_TOKEN
        r = sess.get("https://www.tiktok.com/api-live/user/room/", params=params)
        if r.status_code == 200 and r.content:
            data = r.json().get("data") or {}
            user = data.get("user") or {}
            uid = str(user.get("id") or user.get("uid") or "").strip()
            if uid.isdigit():
                return uid
    except Exception:
        pass
    # Endpoint 2: Web user detail fallback
    try:
        params = {"aid": "1988", "uniqueId": CORE_TARGET}
        if MS_TOKEN:
            params["msToken"] = MS_TOKEN
        r = sess.get("https://www.tiktok.com/api/user/detail/", params=params)
        if r.status_code == 200 and r.content:
            user = ((r.json().get("userInfo") or {}).get("user") or {})
            uid = str(user.get("id") or "").strip()
            if uid.isdigit():
                return uid
    except Exception:
        pass
    return ""


def _check_circle_host(sess, host: str, target_uid: str) -> tuple[bool, bool]:
    """Check a specific known-circle host's active room & LinkMic info. Returns (valid_check, target_present)."""
    try:
        params = {"aid": "1988", "sourceType": "54", "uniqueId": host}
        if MS_TOKEN:
            params["msToken"] = MS_TOKEN
        r = sess.get("https://www.tiktok.com/api-live/user/room/", params=params)
        if r.status_code != 200 or not r.content:
            return False, False
        payload = r.json()
        data = payload.get("data") or {}
        if not data:
            return False, False
        live_room = data.get("liveRoom") or {}
        status = int(live_room.get("status") or 0)
        room_id = str(live_room.get("roomId") or (data.get("user") or {}).get("roomId") or "").strip()
        if status != 2 or not room_id or room_id == "0":
            return True, False
        if _blob_contains_target(_extract_linkmic_blobs(live_room), target_uid):
            return True, True
        # Query webcast room info for full link_mic payload
        r2_params = {"aid": "1988", "room_id": room_id}
        if MS_TOKEN:
            r2_params["msToken"] = MS_TOKEN
        r2 = sess.get("https://webcast.tiktok.com/webcast/room/info/", params=r2_params)
        if r2.status_code == 200 and r2.content:
            r2_data = r2.json().get("data") or {}
            if r2_data:
                return True, _blob_contains_target(_extract_linkmic_blobs(r2_data), target_uid)
        return True, False
    except Exception:
        return False, False


def start_guest_hunter_thread(
    radar_stats: dict,
    guest_host_label: dict,
    guest_miss_count: dict,
    on_guest_found,
    on_guest_left,
    is_core_live_fn,
    is_stopping_fn,
    extra_host: str = "",
) -> threading.Thread | None:
    if not COOKIE_JAR:
        radar_stats["cookie_checked"] = True
        radar_stats["cookie_ok"] = False
        radar_stats["last_err"] = "Missing TIKTOK_COOKIES"
        return None
    try:
        from curl_cffi import requests as cf_requests
    except Exception:
        radar_stats["last_err"] = "curl_cffi unavailable"
        return None

    circle = load_known_circle()
    known_hosts: set[str] = set(circle["hosts"])
    if extra_host and HOST_RE.fullmatch(extra_host) and extra_host != CORE_TARGET:
        known_hosts.add(extra_host)
    radar_stats["target_uid"] = circle["target_user_id"]

    cookies = dict(COOKIE_JAR)
    if IDC and "tt-target-idc" not in cookies:
        cookies["tt-target-idc"] = IDC
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.tiktok.com/live",
        "Origin": "https://www.tiktok.com",
    }
    base_feed_endpoints = [
        {"aid": "1988", "app_name": "tiktok_web", "device_platform": "web_pc", "channel_id": "42", "req_from": "webapp_following"},
        {"aid": "1988", "app_name": "tiktok_web", "device_platform": "web_pc", "channel_id": "86", "req_from": "pc_web_following_live"},
        {"aid": "1988", "app_name": "tiktok_web", "device_platform": "web_pc", "channel_id": "21", "req_from": "feed_following"},
    ]

    def hunter_loop() -> None:
        while not is_stopping_fn():
            radar_stats["scans"] += 1
            active_guest_hosts: set[str] = set()
            checked_circle_hosts: set[str] = set()
            valid_feed_eps = 0

            try:
                with cf_requests.Session(impersonate="chrome", headers=headers, cookies=cookies, timeout=15) as sess:
                    if radar_stats["scans"] == 1 or radar_stats["scans"] % 15 == 0:
                        try:
                            pr_params = {"aid": "1988"}
                            if MS_TOKEN:
                                pr_params["msToken"] = MS_TOKEN
                            pr = sess.get("https://www.tiktok.com/passport/web/account/info/", params=pr_params)
                            pdata = (pr.json().get("data") or {}) if (pr.status_code == 200 and pr.content) else {}
                            radar_stats["cookie_checked"] = True
                            radar_stats["cookie_ok"] = bool(
                                pdata.get("user_id_str") or pdata.get("user_id") or pdata.get("username")
                            )
                        except Exception as exc:
                            radar_stats["cookie_checked"] = True
                            radar_stats["cookie_ok"] = False
                            radar_stats["last_err"] = type(exc).__name__

                    if not radar_stats.get("target_uid"):
                        uid = _resolve_target_uid(sess, "")
                        if uid:
                            radar_stats["target_uid"] = uid
                            print(f"[radar] Resolved {CORE_TARGET} user_id={uid}")

                    target_uid = radar_stats.get("target_uid") or ""

                    # 1) Scan Following Live Feed
                    for ep in base_feed_endpoints:
                        try:
                            params = dict(ep)
                            if MS_TOKEN:
                                params["msToken"] = MS_TOKEN
                            r = sess.get("https://webcast.tiktok.com/webcast/feed/", params=params)
                            if r.status_code != 200 or not r.content:
                                continue
                            payload = r.json()
                            items = payload.get("data")
                            if not isinstance(items, list) or len(items) == 0:
                                continue
                            valid_feed_eps += 1
                            radar_stats["rooms"] += len(items)
                            for item in items:
                                room = item.get("data") or item.get("room") or item
                                if not isinstance(room, dict):
                                    continue
                                owner = room.get("owner") or {}
                                host_id = str(owner.get("display_id") or owner.get("unique_id") or "").strip().lower()
                                if not host_id or host_id == CORE_TARGET or not HOST_RE.fullmatch(host_id):
                                    continue
                                if _blob_contains_target(_extract_linkmic_blobs(room), target_uid):
                                    active_guest_hosts.add(host_id)
                                    known_hosts.add(host_id)
                        except Exception as exc:
                            radar_stats["last_err"] = type(exc).__name__

                    # 2) Scan Known Circle & currently tracked guest hosts directly
                    probe_hosts = set(known_hosts) | set(guest_host_label.keys())
                    radar_stats["circle_size"] = len(probe_hosts)
                    for host in list(probe_hosts):
                        if is_stopping_fn():
                            break
                        valid_c, found = _check_circle_host(sess, host, target_uid)
                        if valid_c:
                            checked_circle_hosts.add(host)
                        if found:
                            active_guest_hosts.add(host)
                            known_hosts.add(host)

                    if valid_feed_eps > 0 or checked_circle_hosts:
                        radar_stats["valid_scans"] += 1

                    # Activate detected guest hosts (unless f_oody7 is live solo/hosting their own room)
                    if active_guest_hosts and not is_core_live_fn():
                        for host_id in active_guest_hosts:
                            guest_miss_count[host_id] = 0
                            on_guest_found(host_id, CORE_TARGET)

                    # Departure detection ONLY on verified non-empty scans; stops recording even if host stays live
                    for gh in list(guest_host_label.keys()):
                        if gh in active_guest_hosts:
                            guest_miss_count[gh] = 0
                            continue
                        if valid_feed_eps == 0 and gh not in checked_circle_hosts:
                            continue
                        guest_miss_count[gh] = guest_miss_count.get(gh, 0) + 1
                        if guest_miss_count[gh] >= 6:
                            on_guest_left(gh)
            except Exception as exc:
                radar_stats["last_err"] = type(exc).__name__
            time.sleep(45)

    th = threading.Thread(target=hunter_loop, name="guest-hunter", daemon=True)
    th.start()
    return th
