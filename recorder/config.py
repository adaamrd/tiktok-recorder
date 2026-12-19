import json
import os
import re
from datetime import datetime, timedelta, timezone

CORE_TARGETS = ["f_oody7", ".p2jt"]
ICONS = {"f_oody7": "🟣", ".p2jt": "🔵"}

# Fast live-start detection (15s direct probe + periodic TikRec fallback, 20s error retry)
FAST_POLL_SEC = 15
FAST_RETRY_SEC = 20
TIKREC_MIN_GAP_SEC = 45

REPO = os.environ.get("REPO") or os.environ.get("GH_REPO") or "adaamrd/tiktok-recorder"
OUT_DIR = os.path.abspath("recordings")

# Upload per-file limit (safely below GitHub's 2 GiB = 2,147,483,648 bytes cap)
SPLIT_SIZE_BYTES = 1_850_000_000
TARGET_SEGMENT_BYTES = 1_650_000_000
HARD_ASSET_CAP_BYTES = 1_980_000_000

# Continuous recording ceilings (single stream vs multi-stream adaptive caps)
MAX_CONTINUOUS_RAW_BYTES = 6_000_000_000
MULTI_STREAM_TWO_MAX_RAW_BYTES = 2_800_000_000
MULTI_STREAM_THREE_MAX_RAW_BYTES = 1_850_000_000
MIN_FREE_DISK_BYTES = 4_000_000_000
DISK_RELIEF_THRESHOLD_BYTES = 5_500_000_000
MULTI_STREAM_SD_MIN_FREE_BYTES = 7_500_000_000
MULTI_STREAM_PREVIEW_MIN_FREE_BYTES = 6_500_000_000
CHAT_SIGN_MIN_GAP_SEC = 6.0

# Live Preview (Auto every 45 min + On-Demand via snapshot_now.yml) with A/B slot rotation
PREVIEW_INTERVAL_SEC = 45 * 60
PREVIEW_COOLDOWN_SEC = 90
PREVIEW_MIN_STREAM_BYTES = 5_000_000
PREVIEW_MIN_FREE_DISK_BYTES = 6_000_000_000
SNAPSHOT_POLL_INTERVAL_SEC = 30

MIN_VIDEO_BYTES = 500_000
STALL_TIMEOUT_SEC = 180
SESSION_WINDOW_SEC = 8 * 3600
MAX_CONCURRENT_GUESTS = 6
REMOTE_VERIFY_RATIO = 0.98

PREFERRED_QUALITIES = ("origin", "or4", "uhd_60", "hd_60", "hd", "sd", "ld")
BANNED_QUALITIES = {"ao"}

IRAQ_TZ = timezone(timedelta(hours=3))


def iraq_now_str() -> str:
    return datetime.now(IRAQ_TZ).strftime("%Y-%m-%d %I:%M %p")


def get_initial_users() -> list[str]:
    users = list(CORE_TARGETS)
    extra = os.environ.get("EXTRA_HOST", "").strip().lstrip("@").lower()
    if extra and re.fullmatch(r"[a-z0-9._]{2,35}", extra) and extra not in users:
        users.append(extra)
    return users


def get_max_seconds() -> int:
    try:
        hours = float(os.environ.get("RUN_HOURS", "5"))
    except Exception:
        hours = 5.0
    return int(min(max(hours, 0.25), 4.65) * 3600)


def parse_cookie_secret(raw: str) -> dict[str, str]:
    raw = (raw or "").strip()
    jar: dict[str, str] = {}
    if not raw:
        return jar
    if raw.startswith("[") or raw.startswith("{"):
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and "name" in item and "value" in item:
                        k = str(item["name"]).strip()
                        v = str(item["value"]).strip()
                        if k and v and (k not in jar or len(v) >= len(jar[k])):
                            jar[k] = v
            elif isinstance(data, dict):
                for k, v in data.items():
                    jar[str(k).strip()] = str(v).strip()
            if jar:
                return jar
        except Exception:
            pass
    if "=" in raw and "\t" not in raw:
        for part in re.split(r"[;\n]+", raw):
            s = part.strip()
            if "=" in s and not s.startswith("#"):
                k, v = s.split("=", 1)
                if k.strip():
                    jar[k.strip()] = v.strip()
        if jar:
            return jar
    for line in raw.splitlines():
        sline = line.strip()
        if sline.startswith("#HttpOnly_"):
            sline = sline[len("#HttpOnly_"):]
        elif sline.startswith("#") or not sline:
            continue
        cols = sline.split("\t")
        if len(cols) >= 7 and cols[5].strip():
            jar[cols[5].strip()] = cols[6].strip()
    if not jar and len(raw) >= 16 and " " not in raw:
        jar["sessionid"] = raw
        jar["sessionid_ss"] = raw
    return jar


def get_cookie_bundle() -> tuple[dict[str, str], str, str, str]:
    jar = parse_cookie_secret(os.environ.get("TIKTOK_COOKIES", ""))
    sid = jar.get("sessionid_ss") or jar.get("sessionid") or jar.get("sid_tt") or ""
    idc = jar.get("tt-target-idc") or jar.get("store-idc") or "alisg"
    ms_token = jar.get("msToken") or jar.get("mstoken") or ""
    return jar, sid, idc, ms_token


def validate_cookie_jar(cookie_jar: dict[str, str], idc: str, ms_token: str = "") -> bool:
    """Verify session cookies once at startup so expired cookies never poison upstream requests."""
    if not cookie_jar:
        return False
    try:
        from curl_cffi import requests as cf_requests
        params = {"aid": "1988", "app_name": "tiktok_web", "device_platform": "web_pc"}
        if ms_token:
            params["msToken"] = ms_token
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.tiktok.com/live",
            "x-tt-target-idc": idc,
        }
        with cf_requests.Session(impersonate="chrome", headers=headers, cookies=cookie_jar, timeout=10) as sess:
            r = sess.get("https://www.tiktok.com/passport/web/account/info/", params=params)
            if r.status_code == 200 and r.content:
                pdata = r.json().get("data") or {}
                return bool(pdata.get("user_id_str") or pdata.get("user_id") or pdata.get("username"))
    except Exception:
        pass
    return False


def write_upstream_cookies_json(sid: str, idc: str) -> None:
    c_path = os.path.join("tiktok-live-recorder", "src", "cookies.json")
    if not os.path.isdir(os.path.dirname(c_path)):
        return
    payload = {"sessionid_ss": sid, "tt-target-idc": idc} if sid else {}
    try:
        with open(c_path, "w", encoding="utf-8") as cf:
            json.dump(payload, cf)
    except Exception:
        pass


def _resolve_known_circle_path(path: str | None = None) -> str | None:
    candidates = []
    if path:
        candidates.append(path)
    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(pkg_dir, "known_circle.json"))
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return None


def load_known_circle_config(path: str | None = None) -> tuple[list[str], dict[str, str]]:
    resolved = _resolve_known_circle_path(path)
    if not resolved:
        return [], {}
    try:
        with open(resolved, "r", encoding="utf-8") as f:
            data = json.load(f)
        hosts_raw = data.get("hosts", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        cleaned: list[str] = []
        for h in hosts_raw:
            u = str(h or "").strip().lstrip("@").lower()
            if u and u not in CORE_TARGETS and re.fullmatch(r"[a-z0-9._]{2,35}", u) and u not in cleaned:
                cleaned.append(u)
        preset_uids: dict[str, str] = {}
        if isinstance(data, dict):
            t_name = str(data.get("target") or CORE_TARGETS[0]).strip().lstrip("@").lower()
            t_uid = str(data.get("target_user_id") or "").strip()
            if t_name and t_uid.isdigit() and len(t_uid) >= 6:
                preset_uids[t_name] = t_uid
            uid_map = data.get("target_user_ids")
            if isinstance(uid_map, dict):
                for k, v in uid_map.items():
                    uname = str(k or "").strip().lstrip("@").lower()
                    uid_s = str(v or "").strip()
                    if uname and uid_s.isdigit() and len(uid_s) >= 6:
                        preset_uids[uname] = uid_s
        return cleaned, preset_uids
    except Exception:
        return [], {}


def load_known_circle(path: str | None = None) -> list[str]:
    hosts, _ = load_known_circle_config(path)
    return hosts
