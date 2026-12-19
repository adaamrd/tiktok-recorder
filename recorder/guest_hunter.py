import re
import threading
import time

from recorder.config import CORE_TARGETS, load_known_circle_config

LINKMIC_KEYS = (
    "link_mic",
    "linker_detail",
    "multi_live",
    "social_interaction",
    "linked_user_list",
    "link_mic_info",
    "linkmic_layout",
)

FORBIDDEN_SCAN_KEYS = {
    "recommend_reason",
    "recommend_info",
    "title",
    "comments",
    "comment",
    "content",
    "share_url",
    "bio",
    "signature",
}


def _collect_identities_recursive(obj, unique_ids: set[str], user_ids: set[str]) -> None:
    """Extract ONLY genuine user_id and unique_id/display_id fields from LinkMic structures."""
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, (int, str)):
                s = str(item).strip()
                if s.isdigit() and len(s) >= 6:
                    user_ids.add(s)
            else:
                _collect_identities_recursive(item, unique_ids, user_ids)
        return
    if not isinstance(obj, dict):
        return
    for k, v in obj.items():
        kl = str(k).lower()
        if kl in FORBIDDEN_SCAN_KEYS:
            continue
        if kl in ("unique_id", "display_id") and isinstance(v, str):
            u = v.strip().lstrip("@").lower()
            if u:
                unique_ids.add(u)
        elif kl in ("user_id", "user_id_str", "uid", "id", "id_str", "rival_anchor_id") and isinstance(v, (int, str)):
            s = str(v).strip()
            if s.isdigit() and len(s) >= 6:
                user_ids.add(s)
        elif kl in ("audience_id_list", "linked_user_ids", "guest_ids") and isinstance(v, list):
            for item in v:
                s = str(item).strip()
                if s.isdigit() and len(s) >= 6:
                    user_ids.add(s)
        elif isinstance(v, (dict, list)):
            _collect_identities_recursive(v, unique_ids, user_ids)


def extract_linkmic_guest_identities(room: dict) -> tuple[set[str], set[str]]:
    unique_ids: set[str] = set()
    user_ids: set[str] = set()
    if not isinstance(room, dict):
        return unique_ids, user_ids
    for key in LINKMIC_KEYS:
        blob = room.get(key)
        if blob:
            _collect_identities_recursive(blob, unique_ids, user_ids)
    return unique_ids, user_ids


def _has_linkmic_signal(room: dict) -> bool:
    if not isinstance(room, dict):
        return False
    for key in LINKMIC_KEYS:
        val = room.get(key)
        if isinstance(val, dict) and val:
            return True
        if isinstance(val, list) and val:
            return True
    return bool(room.get("with_linkmic") or room.get("linkmic_display_type"))


class GuestHunter:
    def __init__(
        self,
        cookie_jar: dict[str, str],
        idc: str,
        ms_token: str,
        is_global_stop,
        on_guest_detected,
        on_guest_departed,
    ):
        self.cookie_jar = cookie_jar
        self.idc = idc
        self.ms_token = ms_token
        self.is_global_stop = is_global_stop
        self.on_guest_detected = on_guest_detected
        self.on_guest_departed = on_guest_departed

        circle_hosts, preset_uids = load_known_circle_config()
        self.known_circle: set[str] = set(circle_hosts)
        self.active_guest_hosts: dict[str, str] = {}   # currently active host -> target_user
        self.guest_labels: dict[str, str] = {}         # persistent host -> target_user (retained for post-departure uploads)
        self.guest_miss_count: dict[str, int] = {}
        self.target_user_ids: dict[str, str] = dict(preset_uids)
        self._lock = threading.Lock()

        self.stats = {
            "cookie_status": "missing" if not cookie_jar else "checking",
            "valid_scans": 0,
            "rooms": 0,
            "guests": 0,
            "uid_resolved": len(self.target_user_ids) >= len(CORE_TARGETS),
            "feed_blocked": False,
            "last_err": "",
        }

    def get_cookie_badge(self) -> str:
        st = self.stats["cookie_status"]
        if st == "ok":
            return "🟢 صالحة ومفعّلة"
        if st == "invalid":
            return "🔴 منتهية أو مرفوضة"
        if st == "missing":
            return "⚪ غير مضبوطة"
        return "🟡 قيد الفحص"

    def get_host_target(self, host: str) -> str | None:
        with self._lock:
            return self.active_guest_hosts.get(host) or self.guest_labels.get(host)

    def _base_params(self, extra: dict | None = None) -> dict:
        p = {"aid": "1988", "app_name": "tiktok_web", "device_platform": "web_pc"}
        if self.ms_token:
            p["msToken"] = self.ms_token
        if extra:
            p.update(extra)
        return p

    def _resolve_target_user_ids(self, sess) -> None:
        from curl_cffi import requests as cf_requests
        for target in CORE_TARGETS:
            if target in self.target_user_ids:
                continue
            for use_sess in (True, False):
                try:
                    if use_sess:
                        r = sess.get(
                            "https://www.tiktok.com/api-live/user/room/",
                            params=self._base_params({"sourceType": "54", "uniqueId": target}),
                        )
                    else:
                        r = cf_requests.get(
                            "https://www.tiktok.com/api-live/user/room/",
                            params={"aid": "1988", "app_name": "tiktok_web", "device_platform": "web_pc", "sourceType": "54", "uniqueId": target},
                            headers={"Accept": "application/json, text/plain, */*", "Referer": f"https://www.tiktok.com/@{target}/live"},
                            impersonate="chrome",
                            timeout=12,
                        )
                    if r.status_code == 200 and r.content:
                        data = r.json().get("data") or {}
                        user = data.get("user") or {}
                        uid = str(user.get("id") or user.get("uid") or "").strip()
                        if uid.isdigit() and len(uid) >= 6:
                            self.target_user_ids[target] = uid
                            print(f"[guest_hunter] Resolved {target} user_id={uid}", flush=True)
                            break
                except Exception:
                    pass
            if target in self.target_user_ids:
                continue
            try:
                r = sess.get(f"https://www.tiktok.com/@{target}")
                if r.status_code == 200 and r.text:
                    m = re.search(rf'"uniqueId":"{re.escape(target)}"[^}}]{{0,400}}?"id":"(\d{{6,}})"', r.text, re.I)
                    if not m:
                        m = re.search(rf'"id":"(\d{{6,}})"[^}}]{{0,400}}?"uniqueId":"{re.escape(target)}"', r.text, re.I)
                    if m:
                        self.target_user_ids[target] = m.group(1)
                        print(f"[guest_hunter] Resolved {target} user_id={m.group(1)} (profile)", flush=True)
            except Exception:
                pass
        self.stats["uid_resolved"] = len(self.target_user_ids) >= len(CORE_TARGETS)

    def _matches_target(self, room: dict) -> str | None:
        uids_str, uids_num = extract_linkmic_guest_identities(room)
        for target in CORE_TARGETS:
            t_uid = self.target_user_ids.get(target)
            if target in uids_str or (t_uid and t_uid in uids_num):
                return target
        return None

    def _fetch_room_info(self, sess, room_id: str) -> dict | None:
        """Fetch full /webcast/room/info/ payload (deliberately omitting anchor_id)."""
        if not room_id or room_id == "0":
            return None
        try:
            rr = sess.get(
                "https://webcast.tiktok.com/webcast/room/info/",
                params=self._base_params({"room_id": room_id}),
            )
            if rr.status_code != 200 or not rr.content:
                return None
            room_data = rr.json().get("data")
            return room_data if isinstance(room_data, dict) else None
        except Exception:
            return None

    def _check_host_room_direct(self, sess, host: str) -> tuple[bool, str | None]:
        """Returns (confirmed_checked, matched_target_or_None). Never treats errors as departure."""
        try:
            r = sess.get(
                "https://www.tiktok.com/api-live/user/room/",
                params=self._base_params({"sourceType": "54", "uniqueId": host}),
            )
            if r.status_code != 200 or not r.content:
                return False, None
            body = r.json()
            data = body.get("data")
            if not isinstance(data, dict):
                return False, None
            live_room = data.get("liveRoom") or {}
            status = live_room.get("status")
            room_id = str(live_room.get("roomId") or (data.get("user") or {}).get("roomId") or "").strip()
            if status != 2 or not room_id or room_id == "0":
                return True, None
            matched_live = self._matches_target(live_room)
            if matched_live:
                return True, matched_live
            room_data = self._fetch_room_info(sess, room_id)
            if not room_data:
                return False, None
            return True, self._matches_target(room_data)
        except Exception:
            return False, None

    def start(self) -> threading.Thread | None:
        if not self.cookie_jar:
            print("[guest_hunter] TIKTOK_COOKIES empty; radar disabled.", flush=True)
            return None
        try:
            from curl_cffi import requests as cf_requests
        except Exception:
            print("[guest_hunter] curl_cffi unavailable; radar disabled.", flush=True)
            return None

        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.tiktok.com/live",
            "x-tt-target-idc": self.idc,
        }
        feed_endpoints = [
            {"channel_id": "42", "req_from": "webapp_following"},
            {"channel_id": "86", "req_from": "pc_web_following_live"},
            {"channel_id": "21", "req_from": "feed_following"},
        ]

        def hunter_loop() -> None:
            cycle = 0
            while not self.is_global_stop():
                cycle += 1
                detected_now: dict[str, str] = {}
                confirmed_hosts_checked: set[str] = set()
                non_empty_feed_hits = 0
                feed_blocked_hits = 0
                deep_probe_candidates: list[tuple[str, str]] = []
                seen_deep: set[str] = set()

                try:
                    with cf_requests.Session(
                        impersonate="chrome",
                        headers=headers,
                        cookies=self.cookie_jar,
                        timeout=15,
                    ) as sess:
                        if cycle == 1 or cycle % 15 == 0:
                            try:
                                pr = sess.get(
                                    "https://www.tiktok.com/passport/web/account/info/",
                                    params=self._base_params(),
                                )
                                pdata = (pr.json().get("data") or {}) if (pr.status_code == 200 and pr.content) else {}
                                ok = bool(pdata.get("user_id_str") or pdata.get("user_id") or pdata.get("username"))
                                self.stats["cookie_status"] = "ok" if ok else "invalid"
                            except Exception:
                                self.stats["cookie_status"] = "invalid"

                        # Immediately resolve any missing target user_ids on cycle 1 instead of waiting 30 cycles
                        if len(self.target_user_ids) < len(CORE_TARGETS) or cycle % 30 == 0:
                            self._resolve_target_user_ids(sess)

                        # 1) Following live feeds
                        for ep in feed_endpoints:
                            try:
                                r = sess.get(
                                    "https://webcast.tiktok.com/webcast/feed/",
                                    params=self._base_params(ep),
                                )
                                if r.status_code in (401, 403):
                                    feed_blocked_hits += 1
                                    continue
                                if r.status_code != 200 or not r.content:
                                    continue
                                items = r.json().get("data") or []
                                if not items:
                                    continue
                                non_empty_feed_hits += 1
                                self.stats["rooms"] += len(items)
                                for item in items:
                                    room = item.get("data") or item.get("room") or item
                                    if not isinstance(room, dict):
                                        continue
                                    owner = room.get("owner") or {}
                                    host_id = str(owner.get("display_id") or owner.get("unique_id") or "").strip().lower()
                                    if not host_id or host_id in CORE_TARGETS or not re.fullmatch(r"[a-z0-9._]{2,35}", host_id):
                                        continue
                                    confirmed_hosts_checked.add(host_id)
                                    matched = self._matches_target(room)
                                    if matched:
                                        detected_now[host_id] = matched
                                    elif host_id not in seen_deep and _has_linkmic_signal(room):
                                        rid = str(room.get("id_str") or room.get("id") or room.get("room_id") or "").strip()
                                        if rid.isdigit() and rid != "0":
                                            seen_deep.add(host_id)
                                            deep_probe_candidates.append((host_id, rid))
                            except Exception as exc:
                                self.stats["last_err"] = type(exc).__name__

                        self.stats["feed_blocked"] = (non_empty_feed_hits == 0 and feed_blocked_hits >= len(feed_endpoints))

                        # 1b) Deep /webcast/room/info/ inspection for LinkMic-active feed rooms
                        for host_id, rid in deep_probe_candidates[:10]:
                            if self.is_global_stop() or host_id in detected_now:
                                continue
                            full_room = self._fetch_room_info(sess, rid)
                            if full_room:
                                matched = self._matches_target(full_room)
                                if matched:
                                    detected_now[host_id] = matched

                        # 2) Direct LinkMic check for known_circle + currently tracked guest hosts
                        with self._lock:
                            probe_hosts = list((self.known_circle | set(self.active_guest_hosts.keys())) - set(detected_now.keys()))
                        for host in probe_hosts[:15]:
                            if self.is_global_stop():
                                break
                            checked, matched = self._check_host_room_direct(sess, host)
                            if checked:
                                confirmed_hosts_checked.add(host)
                                if matched:
                                    detected_now[host] = matched

                        if non_empty_feed_hits > 0 or confirmed_hosts_checked:
                            self.stats["valid_scans"] += 1

                        # Activate detected guest hosts
                        for host_id, t_user in detected_now.items():
                            with self._lock:
                                is_new = host_id not in self.active_guest_hosts
                                self.active_guest_hosts[host_id] = t_user
                                self.guest_labels[host_id] = t_user
                                self.known_circle.add(host_id)
                                self.guest_miss_count[host_id] = 0
                            if is_new:
                                self.stats["guests"] += 1
                                print(f"[guest_hunter] Detected {t_user} as guest at @{host_id}", flush=True)
                            self.on_guest_detected(host_id, t_user)

                        # Departure handling ONLY when we have confirmed valid scan data
                        if non_empty_feed_hits > 0 or confirmed_hosts_checked:
                            with self._lock:
                                tracked = list(self.active_guest_hosts.keys())
                            for gh in tracked:
                                if gh in detected_now:
                                    continue
                                if gh not in confirmed_hosts_checked and non_empty_feed_hits == 0:
                                    continue
                                with self._lock:
                                    self.guest_miss_count[gh] = self.guest_miss_count.get(gh, 0) + 1
                                    misses = self.guest_miss_count[gh]
                                if misses >= 3:
                                    print(f"[guest_hunter] Confirmed guest departure from @{gh}; stopping & uploading.", flush=True)
                                    with self._lock:
                                        self.active_guest_hosts.pop(gh, None)
                                        self.guest_miss_count.pop(gh, None)
                                    self.on_guest_departed(gh)
                except Exception as exc:
                    self.stats["last_err"] = type(exc).__name__

                for _ in range(45):
                    if self.is_global_stop():
                        break
                    time.sleep(1)

        th = threading.Thread(target=hunter_loop, daemon=True, name="guest-hunter")
        th.start()
        return th
