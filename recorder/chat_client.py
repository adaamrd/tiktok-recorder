import asyncio
import json
import os
import threading
import time

from recorder.config import CHAT_SIGN_MIN_GAP_SEC
from recorder.player_builder import clean_emojis

_SIGN_LOCK = threading.Lock()
_LAST_SIGN_TS = 0.0


def _acquire_sign_slot(should_abort, min_gap: float = CHAT_SIGN_MIN_GAP_SEC) -> bool:
    """Globally stagger chat sign requests across concurrent streams to prevent 429 bursts."""
    global _LAST_SIGN_TS
    with _SIGN_LOCK:
        now = time.time()
        wait = (_LAST_SIGN_TS + min_gap) - now
        if wait > 0:
            deadline = now + wait
            while time.time() < deadline:
                if should_abort():
                    return False
                time.sleep(0.5)
        if should_abort():
            return False
        _LAST_SIGN_TS = time.time()
        return True


def fmt_srt_time(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d},000"


def inject_tiktok_live_cookies(client, cookie_jar: dict[str, str], sid: str, idc: str) -> None:
    """Inject session_id, IDC, and cookies only when authenticated mode is explicitly requested."""
    os.environ["WHITELIST_AUTHENTICATED_SESSION_ID_HOST"] = "api.eulerstream.com"
    web = getattr(client, "web", None)
    if web is None:
        return
    if sid:
        set_session = getattr(web, "set_session", None)
        if callable(set_session):
            try:
                set_session(sid, idc)
            except TypeError:
                try:
                    set_session(session_id=sid)
                except Exception:
                    pass
            except Exception:
                pass
        set_sid = getattr(web, "set_session_id", None)
        if callable(set_sid):
            try:
                set_sid(sid)
            except Exception:
                pass
    for target in (getattr(web, "cookies", None), getattr(getattr(web, "_httpx", None), "cookies", None)):
        if target is None:
            continue
        for k in ("sessionid", "sessionid_ss", "sid_tt", "tt-target-idc", "msToken"):
            val = cookie_jar.get(k)
            if val:
                try:
                    target.set(k, val, domain=".tiktok.com")
                except Exception:
                    try:
                        target[k] = val
                    except Exception:
                        pass


def append_jsonl_line(path: str | None, event_obj: dict) -> None:
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event_obj, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
    except Exception:
        pass


def _append_srt_entry(st: dict, elapsed: int, nick: str, text: str) -> None:
    if not st.get("srt"):
        return
    st["cnt"] += 1
    try:
        with open(st["srt"], "a", encoding="utf-8") as f:
            f.write(
                f"{st['cnt']}\n"
                f"{fmt_srt_time(elapsed)} --> {fmt_srt_time(elapsed + 4)}\n"
                f"[{nick}]: {text}\n\n"
            )
    except Exception:
        pass


def _buffer_pre_event(st: dict, event_obj: dict) -> None:
    now = time.time()
    buf = st.setdefault("pre_events", [])
    buf.append((now, event_obj))
    cutoff = now - 25.0
    if len(buf) > 300 or (buf and buf[0][0] < cutoff):
        st["pre_events"] = [(ts, ev) for ts, ev in buf[-300:] if ts >= cutoff]


def flush_pre_events(st: dict) -> None:
    """Must be called while holding st['lock'] right after st['start'] and st['jsonl'] are set."""
    start_ts = st.get("start")
    buf = st.get("pre_events")
    if not start_ts or not buf:
        return
    for ts, ev in buf:
        if ts < start_ts - 2.0:
            continue
        elapsed = max(0, int(ts - start_ts))
        out = dict(ev)
        out["t"] = elapsed
        if out.get("type") == "chat":
            _append_srt_entry(st, elapsed, str(out.get("u", "User")), str(out.get("c", "")))
        append_jsonl_line(st.get("jsonl"), out)
    st["pre_events"] = []


def start_chat_thread(
    username: str,
    st: dict,
    cookie_jar: dict[str, str],
    sid: str,
    idc: str,
    is_global_stop,
) -> threading.Thread:
    from TikTokLive import TikTokLiveClient
    from TikTokLive.events import (
        CommentEvent,
        ConnectEvent,
        GiftEvent,
        LikeEvent,
        LinkMicArmiesEvent,
        RoomUserSeqEvent,
    )

    sign_key = (os.environ.get("EULERSTREAM_API_KEY") or os.environ.get("SIGN_API_KEY") or "").strip()
    if sign_key:
        os.environ["SIGN_API_KEY"] = sign_key
        try:
            from TikTokLive.client.web.web_settings import WebDefaults
            WebDefaults.tiktok_sign_api_key = sign_key
        except Exception:
            pass

    def should_stop() -> bool:
        return bool(st.get("stopped") or is_global_stop())

    def has_active_stream() -> bool:
        return bool(st.get("active_flv"))

    def run_loop() -> None:
        last_err_log = 0.0
        use_auth = False
        rate_backoff = 0

        while not should_stop():
            # Stay completely silent (0 EulerStream calls) until video recording actually starts
            if not has_active_stream():
                rate_backoff = 0
                time.sleep(1.5)
                continue

            if not _acquire_sign_slot(lambda: should_stop() or not has_active_stream()):
                continue

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            client = TikTokLiveClient(unique_id=f"@{username}")
            if use_auth and sid:
                inject_tiktok_live_cookies(client, cookie_jar, sid, idc)

            session_state = {"connected": False}

            @client.on(ConnectEvent)
            async def on_connect(event: ConnectEvent):
                session_state["connected"] = True
                print(f"[chat:{username}] Connected to live chat (auth={use_auth})", flush=True)

            @client.on(CommentEvent)
            async def on_comment(event: CommentEvent):
                session_state["connected"] = True
                with st["lock"]:
                    nick = getattr(event.user, "nickname", "User")
                    text = clean_emojis(getattr(event, "comment", ""))
                    if not text:
                        return
                    if not st["start"]:
                        _buffer_pre_event(st, {"type": "chat", "u": nick, "c": text})
                        return
                    elapsed = max(0, int(time.time() - st["start"]))
                    _append_srt_entry(st, elapsed, nick, text)
                    append_jsonl_line(st["jsonl"], {"t": elapsed, "type": "chat", "u": nick, "c": text})

            @client.on(GiftEvent)
            async def on_gift(event: GiftEvent):
                session_state["connected"] = True
                with st["lock"]:
                    if getattr(event.gift, "streakable", False) and not getattr(event, "repeat_end", True):
                        return
                    nick = getattr(event.user, "nickname", "User")
                    gname = getattr(event.gift, "name", "Gift")
                    cnt = int(getattr(event, "repeat_count", 1) or 1)
                    d_cnt = int(getattr(event, "diamond_count", 0) or 0) * cnt
                    ev_obj = {"type": "gift", "u": nick, "c": f"🎁 أرسل {gname} x{cnt}", "d": d_cnt}
                    if not st["start"]:
                        _buffer_pre_event(st, ev_obj)
                        return
                    ev_obj["t"] = max(0, int(time.time() - st["start"]))
                    append_jsonl_line(st["jsonl"], ev_obj)

            @client.on(LinkMicArmiesEvent)
            async def on_pk_points(event: LinkMicArmiesEvent):
                session_state["connected"] = True
                with st["lock"]:
                    if time.time() - st["last_pk"] <= 4:
                        return
                    st["last_pk"] = time.time()
                    try:
                        items = list(getattr(event, "battle_items", {}).values())
                        if len(items) >= 2:
                            s1 = int(getattr(items[0], "total_score", 0) or 0)
                            s2 = int(getattr(items[1], "total_score", 0) or 0)
                            ev_obj = {"type": "pk", "l": s1, "r": s2}
                            if not st["start"]:
                                _buffer_pre_event(st, ev_obj)
                                return
                            ev_obj["t"] = max(0, int(time.time() - st["start"]))
                            append_jsonl_line(st["jsonl"], ev_obj)
                    except Exception:
                        pass

            @client.on(RoomUserSeqEvent)
            async def on_viewers(event: RoomUserSeqEvent):
                session_state["connected"] = True
                with st["lock"]:
                    if time.time() - st["last_stats"] <= 12:
                        return
                    st["last_stats"] = time.time()
                    v = getattr(event, "m_total", 0)
                    sups = []
                    try:
                        for r in getattr(event, "ranks", [])[:4]:
                            sn = getattr(r.user, "nickname", "")
                            if sn:
                                sups.append(sn)
                    except Exception:
                        pass
                    if v or sups:
                        ev_obj = {"type": "stats", "v": str(v) if v else "", "sup": sups}
                        if not st["start"]:
                            _buffer_pre_event(st, ev_obj)
                            return
                        ev_obj["t"] = max(0, int(time.time() - st["start"]))
                        append_jsonl_line(st["jsonl"], ev_obj)

            @client.on(LikeEvent)
            async def on_likes(event: LikeEvent):
                session_state["connected"] = True
                with st["lock"]:
                    if time.time() - st["last_likes"] <= 15:
                        return
                    st["last_likes"] = time.time()
                    tot = getattr(event, "total_likes", 0)
                    if tot:
                        ev_obj = {"type": "stats", "l": str(tot)}
                        if not st["start"]:
                            _buffer_pre_event(st, ev_obj)
                            return
                        ev_obj["t"] = max(0, int(time.time() - st["start"]))
                        append_jsonl_line(st["jsonl"], ev_obj)

            async def _run_session():
                async def _watch_stop():
                    no_stream_since = None
                    while not should_stop():
                        if has_active_stream():
                            no_stream_since = None
                        else:
                            if no_stream_since is None:
                                no_stream_since = time.time()
                            elif time.time() - no_stream_since >= 15.0:
                                break
                        await asyncio.sleep(1.0)
                    if getattr(client, "connected", False):
                        try:
                            await client.disconnect()
                        except Exception:
                            pass

                start_task = asyncio.create_task(client.start())
                watch_task = asyncio.create_task(_watch_stop())
                try:
                    done, pending = await asyncio.wait(
                        {start_task, watch_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                        try:
                            await p
                        except BaseException:
                            pass
                    if start_task in done and not start_task.cancelled():
                        exc = start_task.exception()
                        if exc is not None:
                            raise exc
                finally:
                    if getattr(client, "connected", False):
                        try:
                            await client.disconnect()
                        except Exception:
                            pass

            sleep_sec = 10
            try:
                loop.run_until_complete(_run_session())
                if session_state["connected"]:
                    rate_backoff = 0
            except Exception as exc:
                if session_state["connected"]:
                    rate_backoff = 0
                ename = type(exc).__name__
                emsg = f"{ename} {exc}".lower()
                now = time.time()
                # Handle EulerStream rate-limit / SignAPI errors FIRST — never flip use_auth on rate limit
                if any(k in emsg for k in ("ratelimit", "rate limit", "rate_limit", "429", "signapi", "signaturerate")):
                    rate_backoff = min(180, max(30, rate_backoff * 2 if rate_backoff else 30))
                    sleep_sec = rate_backoff
                    if now - last_err_log > 60:
                        last_err_log = now
                        print(f"[chat:{username}] Sign server rate-limit ({ename}); backing off {sleep_sec}s (auth={use_auth})", flush=True)
                elif any(k in emsg for k in ("offline", "not live", "useroffline")):
                    sleep_sec = 20
                elif not use_auth and sid and any(k in emsg for k in ("age", "restricted", "login", "private", "4003110")):
                    use_auth = True
                    sleep_sec = 6
                    print(f"[chat:{username}] Stream requires login/age-gate ({ename}); switching to authenticated session.", flush=True)
                elif use_auth and any(k in emsg for k in ("authenticated", "whitelist", "401", "403", "session")):
                    use_auth = False
                    sleep_sec = 20
                    print(f"[chat:{username}] Authenticated WS rejected ({ename}); falling back to public mode.", flush=True)
                else:
                    sleep_sec = 15
                    if now - last_err_log > 120:
                        last_err_log = now
                        print(f"[chat:{username}] reconnect ({ename}, auth={use_auth})", flush=True)
            finally:
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.run_until_complete(loop.shutdown_asyncgens())
                except Exception:
                    pass
                finally:
                    loop.close()

            for _ in range(int(sleep_sec)):
                if should_stop() or not has_active_stream():
                    break
                time.sleep(1)

    t = threading.Thread(target=run_loop, daemon=True, name=f"chat-{username}")
    st["chat_thread"] = t
    t.start()
    return t
