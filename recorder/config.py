import json
import os
import re
from datetime import datetime, timedelta, timezone

CORE_TARGETS = ["f_oody7"]
ICONS = {"f_oody7": "🟣"}

REPO = os.environ.get("REPO") or os.environ.get("GH_REPO") or "adaamrd/tiktok-recorder"
OUT_DIR = os.path.abspath("recordings")

SPLIT_SIZE_BYTES = 1_850_000_000  # ~1.85 GB (safely below GitHub's 2 GB asset limit)
MIN_VIDEO_BYTES = 500_000
STALL_TIMEOUT_SEC = 180
SESSION_WINDOW_SEC = 8 * 3600     # 8-hour single-Release unification window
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
                        jar[str(item["name"]).strip()] = str(item["value"]).strip()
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
    idc = jar.get("tt-target-idc") or "alisg"
    ms_token = jar.get("msToken") or jar.get("mstoken") or ""
    return jar, sid, idc, ms_token


def write_upstream_cookies_json(sid: str, idc: str) -> None:
    if not sid:
        return
    c_path = os.path.join("tiktok-live-recorder", "src", "cookies.json")
    if not os.path.isdir(os.path.dirname(c_path)):
        return
    try:
        with open(c_path, "w", encoding="utf-8") as cf:
            json.dump({"sessionid_ss": sid, "tt-target-idc": idc}, cf)
    except Exception:
        pass


def load_known_circle(path: str = "known_circle.json") -> list[str]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        hosts = data.get("hosts", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        cleaned = []
        for h in hosts:
            u = str(h or "").strip().lstrip("@").lower()
            if u and u not in CORE_TARGETS and re.fullmatch(r"[a-z0-9._]{2,35}", u) and u not in cleaned:
                cleaned.append(u)
        return cleaned
    except Exception:
        return []
