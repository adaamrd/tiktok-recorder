import base64
import gzip
import json
import os
import re

from recorder.config import PLAYER_MAX_BYTES, TEMPLATE_HTML_PATH

EMOJI_MAP = {
    "[laughcry]": "😂", "[cry]": "😭", "[smile]": "😊", "[loveface]": "😍",
    "[angry]": "😡", "[scream]": "😱", "[weep]": "😢", "[tears]": "🥹",
    "[flushed]": "😳", "[cool]": "😎", "[proud]": "😏", "[wink]": "😉",
    "[embarrassed]": "😅", "[shock]": "😲", "[thinking]": "🤔", "[clap]": "👏",
    "[thumbsup]": "👍", "[heart]": "❤️", "[fire]": "🔥", "[rose]": "🌹",
}


def clean_emojis(text: str) -> str:
    text = str(text or "")
    for k, v in EMOJI_MAP.items():
        text = text.replace(k, v)
    return re.sub(r"\[[a-zA-Z0-9_]+\]", "😂", text)


def parse_srt(srt_path: str | None) -> list[dict]:
    events: list[dict] = []
    if not srt_path or not os.path.exists(srt_path):
        return events
    with open(srt_path, "r", encoding="utf-8", errors="ignore") as f:
        content = f.read()
    for block in re.split(r"\n\s*\n", content.strip()):
        lines = [ln.strip() for ln in block.strip().splitlines() if ln.strip()]
        if len(lines) >= 3 and "-->" in lines[1]:
            t_part = lines[1].split("-->")[0].strip().split(",")[0]
            parts = t_part.split(":")
            sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2]) if len(parts) == 3 else 0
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
            if line.startswith("Dialogue:"):
                parts = line.split(",", 9)
                if len(parts) >= 10:
                    st = parts[1].strip().split(".")[0]
                    p = st.split(":")
                    sec = int(p[0]) * 3600 + int(p[1]) * 60 + int(p[2]) if len(p) == 3 else 0
                    txt = re.sub(r"\{.*?\}", "", parts[9]).strip()
                    if ":" in txt:
                        u, c = txt.split(":", 1)
                    else:
                        u, c = "User", txt
                    tp = "gift" if "🎁" in c else "chat"
                    events.append({"t": sec, "type": tp, "u": u.strip(), "c": clean_emojis(c.strip())})
    return events


def read_events_file(path: str | None) -> list[dict]:
    """Read either JSONL (append-only lines) or legacy JSON array."""
    if not path or not os.path.exists(path):
        return []
    events: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            head = f.read(64).lstrip()
            f.seek(0)
            if head.startswith("["):
                loaded = json.load(f)
                if isinstance(loaded, list):
                    events = [e for e in loaded if isinstance(e, dict)]
            else:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            events.append(obj)
                    except Exception:
                        continue
    except Exception:
        return []
    return events


def load_and_merge_events(
    jsonl_path: str | None = None,
    json_path: str | None = None,
    srt_path: str | None = None,
    ass_path: str | None = None,
) -> list[dict]:
    """Use JSONL/JSON as authoritative base and merge ONLY missing chat lines from SRT (multiset subtraction)."""
    base_events = read_events_file(jsonl_path) if (jsonl_path and os.path.exists(jsonl_path)) else []
    if not base_events and json_path and os.path.exists(json_path):
        base_events = read_events_file(json_path)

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
        if not isinstance(ev, dict):
            continue
        k = (int(ev.get("t", 0)), str(ev.get("u", "")).strip(), str(ev.get("c", "")).strip())
        extra_counts[k] = extra_counts.get(k, 0) + 1
        if extra_counts[k] > base_counts.get(k, 0):
            merged.append(ev)

    merged.sort(key=lambda x: int(x.get("t", 0)))
    return merged


def compact_events(events: list[dict], max_chat: int = 18000) -> list[dict]:
    cleaned: list[dict] = []
    last_stat_t = -999
    cur_v, cur_l, cur_sup = "", "", []
    for ev in events:
        tp = ev.get("type", "chat")
        t = int(ev.get("t", 0))
        if tp == "stats":
            if ev.get("v"):
                cur_v = str(ev["v"])
            if ev.get("l"):
                cur_l = str(ev["l"])
            if ev.get("sup"):
                cur_sup = [str(s) for s in ev["sup"][:4] if s]
            if t - last_stat_t >= 10:
                last_stat_t = t
                st: dict = {"t": t, "type": "stats"}
                if cur_v:
                    st["v"] = cur_v
                if cur_l:
                    st["l"] = cur_l
                if cur_sup:
                    st["sup"] = cur_sup
                cleaned.append(st)
        elif tp == "pk":
            cleaned.append({"t": t, "type": "pk", "l": int(ev.get("l", 0)), "r": int(ev.get("r", 0))})
        elif tp in ("chat", "gift"):
            u = str(ev.get("u", "User"))[:28]
            c = clean_emojis(str(ev.get("c", "")))[:160]
            if c:
                item: dict = {"t": t, "type": tp, "u": u, "c": c}
                if ev.get("d"):
                    item["d"] = int(ev["d"])
                cleaned.append(item)
    cleaned.sort(key=lambda x: x["t"])
    if max_chat > 0:
        chat_count = sum(1 for e in cleaned if e["type"] == "chat")
        if chat_count > max_chat:
            keep_every = max(2, (chat_count + max_chat - 1) // max_chat)
            idx = 0
            thinned = []
            for e in cleaned:
                if e["type"] != "chat":
                    thinned.append(e)
                else:
                    if idx % keep_every == 0:
                        thinned.append(e)
                    idx += 1
            cleaned = thinned
    return cleaned


def pack_events_compact_arrays(events: list[dict]) -> list[list]:
    """Encode events into compact arrays: 0=chat, 1=gift, 2=stats, 3=pk."""
    out: list[list] = []
    for ev in events:
        tp = ev.get("type", "chat")
        t = int(ev.get("t", 0))
        if tp == "chat":
            out.append([t, 0, ev.get("u", "User"), ev.get("c", "")])
        elif tp == "gift":
            d = int(ev.get("d", 0) or 0)
            if d:
                out.append([t, 1, ev.get("u", "User"), ev.get("c", ""), d])
            else:
                out.append([t, 1, ev.get("u", "User"), ev.get("c", "")])
        elif tp == "stats":
            out.append([t, 2, ev.get("v", ""), ev.get("l", ""), ev.get("sup", [])])
        elif tp == "pk":
            out.append([t, 3, int(ev.get("l", 0)), int(ev.get("r", 0))])
    return out


def _thin_packed_chat(packed_parts: list[dict], keep_ratio: float) -> list[dict]:
    """Thin only chat entries (type 0) proportionally while keeping 100% of gifts, stats, and PK."""
    if keep_ratio >= 0.999:
        return packed_parts
    out_parts = []
    for pt in packed_parts:
        acc = 0.0
        kept = []
        for ev in pt["e"]:
            if ev[1] != 0:
                kept.append(ev)
            else:
                acc += keep_ratio
                if acc >= 1.0:
                    acc -= 1.0
                    kept.append(ev)
        out_parts.append({"p": pt["p"], "v": pt["v"], "th": pt["th"], "e": kept})
    return out_parts


def build_unified_html(parts: list[dict], out_html_path: str, max_bytes: int = PLAYER_MAX_BYTES) -> int:
    """Build single self-contained offline HTML player with Gzip+Base64 compact playlist (<600 KB)."""
    template = TEMPLATE_HTML_PATH.read_text(encoding="utf-8")
    if not parts:
        parts = [{"part": 1, "video_url": "", "thumb_url": "", "events": []}]

    per_part_cap = max(4000, 18000 // max(1, len(parts)))
    packed_base = []
    for idx, pt in enumerate(parts):
        evs = compact_events(pt.get("events") or [], max_chat=per_part_cap)
        packed_base.append({
            "p": int(pt.get("part", idx + 1)),
            "v": str(pt.get("video_url") or ""),
            "th": str(pt.get("thumb_url") or ""),
            "e": pack_events_compact_arrays(evs),
        })

    first_video = packed_base[0]["v"].replace("</", "<\\/")
    first_thumb = packed_base[0]["th"].replace("</", "<\\/")

    ratio = 1.0
    rendered = ""
    for _ in range(10):
        candidate = _thin_packed_chat(packed_base, ratio)
        raw_json = json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        gz_bytes = gzip.compress(raw_json.encode("utf-8"), compresslevel=9)
        b64_payload = base64.b64encode(gz_bytes).decode("ascii")
        rendered = (
            template
            .replace("__FIRST_VIDEO_URL__", first_video)
            .replace("__FIRST_THUMB_URL__", first_thumb)
            .replace("__PLAYLIST_GZIP_B64__", b64_payload)
        )
        size_bytes = len(rendered.encode("utf-8"))
        if size_bytes <= max_bytes or ratio <= 0.08:
            break
        overhead = len(template.encode("utf-8")) + 2048
        avail = max(40_000, max_bytes - overhead)
        cur_payload = max(1, size_bytes - overhead)
        ratio = max(0.08, ratio * (avail / cur_payload) * 0.90)

    tmp_path = f"{out_html_path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(rendered)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, out_html_path)
    return os.path.getsize(out_html_path)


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
    tmp_ass = f"{ass_path}.{os.getpid()}.tmp"
    with open(tmp_ass, "w", encoding="utf-8-sig") as f:
        f.write(hdr)
        for ev in events:
            if ev.get("type") in ("chat", "gift"):
                s = max(0, int(ev["t"]))
                e = s + 2
                st = f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}.00"
                et = f"{e // 3600}:{(e % 3600) // 60:02d}:{e % 60:02d}.00"
                u = str(ev.get("u", "User")).replace(",", " ").replace("{", "").replace("}", "")
                c = clean_emojis(ev.get("c", "")).replace("\n", " ").replace("{", "").replace("}", "")
                f.write(
                    "Dialogue: 0," + st + "," + et + ",TikTokChat,,0,0,0,,{\\c&H0080FFFF&}" + u + ": {\\c&H00FFFFFF&}" + c + "\n"
                )
    os.replace(tmp_ass, ass_path)
