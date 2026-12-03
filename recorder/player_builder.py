import base64
import gzip
import json
import os
import re

EMOJI_MAP = {
    "[laughcry]": "😂", "[cry]": "😭", "[smile]": "😊", "[loveface]": "😍",
    "[angry]": "😡", "[scream]": "😱", "[weep]": "😢", "[tears]": "🥹",
    "[flushed]": "😳", "[cool]": "😎", "[proud]": "😏", "[wink]": "😉",
    "[embarrassed]": "😅", "[shock]": "😲", "[thinking]": "🤔", "[clap]": "👏",
    "[thumbsup]": "👍", "[heart]": "❤️", "[fire]": "🔥", "[rose]": "🌹",
}

MAX_B64_PAYLOAD_BYTES = 540_000  # Keeps final TikTok_Player.html comfortably under 600 KB


def clean_emojis(text: str) -> str:
    text = str(text or "")
    for k, v in EMOJI_MAP.items():
        text = text.replace(k, v)
    return re.sub(r"\[[a-zA-Z0-9_]+\]", "😂", text)


def parse_jsonl(jsonl_path: str | None) -> list[dict]:
    events: list[dict] = []
    if not jsonl_path or not os.path.exists(jsonl_path):
        return events
    with open(jsonl_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
                if isinstance(ev, dict):
                    events.append(ev)
            except Exception:
                continue
    return events


def parse_json_array(json_path: str | None) -> list[dict]:
    if not json_path or not os.path.exists(json_path):
        return []
    try:
        with open(json_path, "r", encoding="utf-8", errors="ignore") as f:
            loaded = json.load(f)
        if isinstance(loaded, list):
            return [e for e in loaded if isinstance(e, dict)]
    except Exception:
        pass
    return []


def parse_srt(srt_path: str | None) -> list[dict]:
    events: list[dict] = []
    if not srt_path or not os.path.exists(srt_path):
        return events
    with open(srt_path, "r", encoding="utf-8", errors="ignore") as f:
        content = f.read()
    for block in re.split(r"\n\s*\n", content.strip()):
        lines = [l.strip() for l in block.strip().splitlines() if l.strip()]
        if len(lines) >= 3 and "-->" in lines[1]:
            t_part = lines[1].split("-->")[0].strip().split(",")[0]
            parts = t_part.split(":")
            try:
                sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2]) if len(parts) == 3 else 0
            except Exception:
                sec = 0
            msg = " ".join(lines[2:])
            m = re.match(r"^\[(.*?)\]:\s*(.*)$", msg)
            u, c = (m.group(1), m.group(2)) if m else ("User", msg)
            c = clean_emojis(c)
            if c:
                events.append({"t": sec, "type": "chat", "u": u, "c": c})
    return events


def parse_ass(ass_path: str | None) -> list[dict]:
    events: list[dict] = []
    if not ass_path or not os.path.exists(ass_path):
        return events
    with open(ass_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if not line.startswith("Dialogue:"):
                continue
            parts = line.split(",", 9)
            if len(parts) < 10:
                continue
            st = parts[1].strip().split(".")[0]
            p = st.split(":")
            try:
                sec = int(p[0]) * 3600 + int(p[1]) * 60 + int(p[2]) if len(p) == 3 else 0
            except Exception:
                sec = 0
            txt = re.sub(r"\{.*?\}", "", parts[9]).strip()
            if ":" in txt:
                u, c = txt.split(":", 1)
            else:
                u, c = "User", txt
            tp = "gift" if "🎁" in c else "chat"
            c_clean = clean_emojis(c.strip())
            if c_clean:
                events.append({"t": sec, "type": tp, "u": u.strip(), "c": c_clean})
    return events


def load_and_merge_events(
    jsonl_path: str | None = None,
    json_path: str | None = None,
    srt_path: str | None = None,
    ass_path: str | None = None,
) -> list[dict]:
    """Use JSONL/JSON as primary base and merge ONLY missing messages from SRT (no max-count replacement)."""
    base_events = parse_jsonl(jsonl_path) if (jsonl_path and os.path.exists(jsonl_path)) else []
    if not base_events and json_path and os.path.exists(json_path):
        base_events = parse_json_array(json_path)

    srt_events = parse_srt(srt_path) if srt_path else []
    extra_chats = srt_events if srt_events else (parse_ass(ass_path) if ass_path else [])

    base_counts: dict[tuple[int, str, str], int] = {}
    for ev in base_events:
        if ev.get("type") in ("chat", "gift"):
            k = (int(ev.get("t", 0)), str(ev.get("u", "")).strip(), str(ev.get("c", "")).strip())
            base_counts[k] = base_counts.get(k, 0) + 1

    extra_counts: dict[tuple[int, str, str], int] = {}
    merged = list(base_events)
    for ev in extra_chats:
        k = (int(ev.get("t", 0)), str(ev.get("u", "")).strip(), str(ev.get("c", "")).strip())
        extra_counts[k] = extra_counts.get(k, 0) + 1
        if extra_counts[k] > base_counts.get(k, 0):
            merged.append(ev)

    merged.sort(key=lambda x: int(x.get("t", 0)))
    return merged


def slice_events_for_segment(
    events: list[dict],
    start_sec: float,
    end_sec: float | None = None,
    is_last: bool = False,
) -> list[dict]:
    """Slice and shift events to exact keyframe segment boundaries (0.00s sync) carrying forward latest stats."""
    out: list[dict] = []
    last_v, last_l, last_sup = "", "", []
    for ev in events:
        t = float(ev.get("t", 0))
        if t < start_sec:
            if ev.get("type") == "stats":
                if ev.get("v"):
                    last_v = str(ev["v"])
                if ev.get("l"):
                    last_l = str(ev["l"])
                if ev.get("sup"):
                    last_sup = list(ev["sup"])
            continue
        if not is_last and end_sec is not None and t >= end_sec:
            continue
        cp = dict(ev)
        cp["t"] = max(0, int(round(t - start_sec)))
        out.append(cp)
    if start_sec > 0 and (last_v or last_l or last_sup):
        seed = {"t": 0, "type": "stats"}
        if last_v:
            seed["v"] = last_v
        if last_l:
            seed["l"] = last_l
        if last_sup:
            seed["sup"] = last_sup
        out.insert(0, seed)
    return out


def write_jsonl(events: list[dict], jsonl_path: str) -> None:
    tmp = f"{jsonl_path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")
    os.replace(tmp, jsonl_path)


def write_srt(events: list[dict], srt_path: str) -> None:
    def _fmt(sec: int) -> str:
        sec = max(0, int(sec))
        return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d},000"

    tmp = f"{srt_path}.{os.getpid()}.tmp"
    idx = 0
    with open(tmp, "w", encoding="utf-8") as f:
        for ev in events:
            if ev.get("type") == "chat":
                c = clean_emojis(str(ev.get("c", ""))).strip()
                if not c:
                    continue
                idx += 1
                t = max(0, int(ev.get("t", 0)))
                u = str(ev.get("u", "User"))
                f.write(f"{idx}\n{_fmt(t)} --> {_fmt(t + 4)}\n[{u}]: {c}\n\n")
    os.replace(tmp, srt_path)


def compact_events_to_tuples(events: list[dict]) -> list[list]:
    """Encode events as compact arrays: 0=chat, 1=gift, 2=stats, 3=pk."""
    rows: list[list] = []
    last_stat_t = -999
    cur_v, cur_l, cur_sup = "", "", []
    for ev in events:
        tp = ev.get("type", "chat")
        t = max(0, int(ev.get("t", 0)))
        if tp == "stats":
            if ev.get("v"):
                cur_v = str(ev["v"])
            if ev.get("l"):
                cur_l = str(ev["l"])
            if ev.get("sup"):
                cur_sup = [str(s)[:24] for s in ev["sup"][:4] if s]
            if t - last_stat_t >= 10:
                last_stat_t = t
                rows.append([t, 2, cur_v, cur_l, cur_sup])
        elif tp == "pk":
            rows.append([t, 3, int(ev.get("l", 0)), int(ev.get("r", 0))])
        elif tp == "gift":
            u = str(ev.get("u", "User"))[:28]
            c = clean_emojis(str(ev.get("c", "")))[:160]
            d = int(ev.get("d", 0) or 0)
            if c:
                rows.append([t, 1, u, c, d])
        elif tp == "chat":
            u = str(ev.get("u", "User"))[:28]
            c = clean_emojis(str(ev.get("c", "")))[:160]
            if c:
                rows.append([t, 0, u, c])
    rows.sort(key=lambda x: x[0])
    return rows


def _thin_chat_rows(rows: list[list], keep_ratio: float) -> list[list]:
    if keep_ratio >= 0.999:
        return rows
    chat_indices = [i for i, r in enumerate(rows) if r[1] == 0]
    if not chat_indices:
        return rows
    target = max(1, int(len(chat_indices) * keep_ratio))
    step = len(chat_indices) / float(target)
    kept_chat_idx = {chat_indices[min(len(chat_indices) - 1, int(k * step))] for k in range(target)}
    return [r for i, r in enumerate(rows) if r[1] != 0 or i in kept_chat_idx]


def encode_playlist_gzip_b64(parts: list[dict], max_b64_bytes: int = MAX_B64_PAYLOAD_BYTES) -> str:
    """Pack unified playlist with optional SD & Audio tracks into Gzip+Base64 under 600 KB budget."""
    normalized = []
    for idx, pt in enumerate(parts):
        raw_evs = pt.get("events") or []
        tuples = raw_evs if (raw_evs and isinstance(raw_evs[0], list)) else compact_events_to_tuples(raw_evs)
        entry = {
            "p": idx + 1,
            "v": str(pt.get("video_url") or ""),
            "th": str(pt.get("thumb_url") or ""),
            "e": tuples,
        }
        if pt.get("sd_url"):
            entry["sd"] = str(pt["sd_url"])
        if pt.get("audio_url"):
            entry["au"] = str(pt["audio_url"])
        normalized.append(entry)

    keep_ratio = 1.0
    b64_str = ""
    for _ in range(10):
        payload = []
        for p in normalized:
            row = {
                "p": p["p"],
                "v": p["v"],
                "th": p["th"],
                "e": _thin_chat_rows(p["e"], keep_ratio),
            }
            if "sd" in p:
                row["sd"] = p["sd"]
            if "au" in p:
                row["au"] = p["au"]
            payload.append(row)
        raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        gz = gzip.compress(raw_json, compresslevel=9)
        b64_str = base64.b64encode(gz).decode("ascii")
        if len(b64_str) <= max_b64_bytes or keep_ratio <= 0.12:
            break
        ratio_est = (max_b64_bytes / float(len(b64_str))) * 0.88
        keep_ratio = max(0.10, min(keep_ratio * 0.72, keep_ratio * ratio_est))
    return b64_str


def write_ass(events: list[dict], ass_path: str) -> None:
    hdr = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: TikTokChat,sans-serif,32,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,2,1,3,35,35,35,0\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    tmp = f"{ass_path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8-sig") as f:
        f.write(hdr)
        for ev in events:
            if ev.get("type") in ("chat", "gift"):
                s = max(0, int(ev.get("t", 0)))
                e = s + 2
                st = f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}.00"
                et = f"{e // 3600}:{(e % 3600) // 60:02d}:{e % 60:02d}.00"
                u = str(ev.get("u", "User")).replace(",", " ").replace("{", "").replace("}", "")
                c = clean_emojis(ev.get("c", "")).replace("\n", " ").replace("{", "").replace("}", "")
                f.write(
                    f"Dialogue: 0,{st},{et},TikTokChat,,0,0,0,,{{\\c&H0080FFFF&}}{u}: {{\\c&H00FFFFFF&}}{c}\n"
                )
    os.replace(tmp, ass_path)


def _resolve_template_path(template_path: str | None = None) -> str:
    if template_path and os.path.exists(template_path):
        return template_path
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(repo_root, "templates", "player.html")


def build_html(parts: list[dict], out_html_path: str, template_path: str | None = None) -> int:
    if not parts:
        return 0
    resolved_tpl = _resolve_template_path(template_path)
    with open(resolved_tpl, "r", encoding="utf-8") as tf:
        tpl = tf.read()

    p0 = parts[0]
    safe_video_url = str(p0.get("video_url") or "").replace("</", "<\\/")
    safe_thumb_url = str(p0.get("thumb_url") or "").replace("</", "<\\/")
    b64_gz = encode_playlist_gzip_b64(parts).replace("</", "<\\/")

    out = (
        tpl.replace("__FIRST_VIDEO_URL__", safe_video_url)
        .replace("__FIRST_THUMB_URL__", safe_thumb_url)
        .replace("__PLAYLIST_GZIP_B64__", b64_gz)
        .replace("__VIDEO_URL__", safe_video_url)
        .replace("__THUMB_URL__", safe_thumb_url)
        .replace("__COMPRESSED_B64__", b64_gz)
    )
    tmp = f"{out_html_path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(out)
    os.replace(tmp, out_html_path)
    return os.path.getsize(out_html_path)
