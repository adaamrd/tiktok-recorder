import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

CORE_TARGET = "f_oody7"
CORE_TARGETS = [CORE_TARGET]

REPO = os.environ.get("REPO", "adaamrd/tiktok-recorder").strip() or "adaamrd/tiktok-recorder"
HOURS = float(os.environ.get("RUN_HOURS", "5") or "5")
MAX_SECONDS = int(min(HOURS, 4.65) * 3600)

SPLIT_SIZE_BYTES = 1_850_000_000
MIN_VIDEO_BYTES = 500_000
STALL_SECONDS = 180
SESSION_WINDOW_SEC = 8 * 3600
MAX_ACTIVE_GUESTS = 6
PLAYER_MAX_BYTES = 580_000

ROOT_DIR = Path(__file__).resolve().parent.parent
OUT_DIR = os.path.abspath("recordings")
TEMPLATE_HTML_PATH = ROOT_DIR / "templates" / "player.html"
KNOWN_CIRCLE_PATH = ROOT_DIR / "recorder" / "known_circle.json"

ICONS = {
    "f_oody7": "🟣",
}


def iraq_now_str() -> str:
    tz_iraq = timezone(timedelta(hours=3))
    return datetime.now(tz_iraq).strftime("%Y-%m-%d %I:%M %p")


def get_initial_users() -> list[str]:
    users = list(CORE_TARGETS)
    extra = os.environ.get("EXTRA_HOST", "").strip().lstrip("@").lower()
    if extra and re.fullmatch(r"[a-z0-9._]{2,35}", extra) and extra not in users:
        users.append(extra)
    return users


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
    if "=" in raw:
        for part in re.split(r"[;\n]+", raw):
            s = part.strip()
            if "=" in s and not s.startswith("#"):
                k, v = s.split("=", 1)
                k = k.strip()
                if k:
                    jar[k] = v.strip()
        if jar:
            return jar
    for line in raw.splitlines():
        sline = line.strip()
        if sline.startswith("#HttpOnly_"):
            sline = sline[len("#HttpOnly_"):]
        elif sline.startswith("#"):
            continue
        cols = sline.split("\t")
        if len(cols) >= 7:
            jar[cols[5].strip()] = cols[6].strip()
    if not jar and len(raw) >= 16 and " " not in raw:
        jar["sessionid"] = raw
        jar["sessionid_ss"] = raw
    return jar


COOKIE_JAR = parse_cookie_secret(os.environ.get("TIKTOK_COOKIES", ""))
SID = COOKIE_JAR.get("sessionid_ss") or COOKIE_JAR.get("sessionid") or COOKIE_JAR.get("sid_tt") or ""
IDC = COOKIE_JAR.get("tt-target-idc") or "alisg"
MS_TOKEN = COOKIE_JAR.get("msToken") or COOKIE_JAR.get("ms_token") or ""


def write_upstream_cookies() -> None:
    if not SID:
        return
    target_dir = Path("tiktok-live-recorder") / "src"
    if not target_dir.is_dir():
        return
    try:
        c_path = target_dir / "cookies.json"
        with open(c_path, "w", encoding="utf-8") as cf:
            json.dump({"sessionid_ss": SID, "tt-target-idc": IDC}, cf)
    except Exception:
        pass
