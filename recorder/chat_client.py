import asyncio
import json
import threading
import time

from recorder.config import COOKIE_JAR, IDC, SID
from recorder.player_builder import clean_emojis


def fmt_srt_time(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d},000"


def _append_jsonl(path: str | None, event: dict) -> None:
    if not path:
        return
    try:
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
    except Exception:
        pass


def _inject_client_session(client) -> bool:
    """Inject session_id, tt-target-idc, and cookie jar into TikTokLiveClient safely."""
    if not SID:
        return False
    injected = False
    web = getattr(client, "web", None)
    if web is not None:
        set_session = getattr(web, "set_session", None)
        if callable(set_session):
            try:
                set_session(SID, IDC)
                injected = True
            except TypeError:
                try:
                    set_session(SID)
                    injected = True
                except Exception:
                    pass
            except Exception:
                pass
        for attr in ("cookies", "_cookies"):
            jar_obj = getattr(web, attr, None)
            if jar_obj is not None and hasattr(jar_obj, "set"):
                for ck, cv in COOKIE_JAR.items():
                    try:
                        jar_obj.set(ck, cv, domain=".tiktok.com")
                        injected = True
                    except Exception:
                        pass
        defaults = getattr(web, "defaults", None)
        if defaults is not None and hasattr(defaults, "tiktok_app_initial_cookies"):
            try:
                defaults.tiktok_app_initial_cookies.update({"sessionid": SID, "sessionid_ss": SID, "tt-target-idc": IDC})
                injected = True
            except Exception:
                pass
    return injected


def disconnect_chat(st: dict) -> None:
    """Cleanly trigger client.disconnect() on its event loop so threads exit without leaking."""
    loop = st.get("chat_loop")
    client = st.get("chat_client")
    if loop and client and not loop.is_closed():
        try:
            disc = getattr(client, "disconnect", None)
            if callable(disc):
                fut = asyncio.run_coroutine_threadsafe(disc(), loop)
                fut.result(timeout=6)
        except Exception:
            pass
        try:
            loop.call_soon_threadsafe(loop.stop)
        except Exception:
            pass


def start_chat_thread(u: str, st: dict, is_stopping_fn) -> threading.Thread:
    from TikTokLive import TikTokLiveClient
    from TikTokLive.events import (
        CommentEvent,
        GiftEvent,
        LikeEvent,
        LinkMicArmiesEvent,
        RoomUserSeqEvent,
    )

    def run_loop() -> None:
        while not st["stopped"] and not is_stopping_fn():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            client = None
            try:
                client = TikTokLiveClient(unique_id=f"@{u}")
                _inject_client_session(client)
                st["chat_loop"] = loop
                st["chat_client"] = client

                @client.on(CommentEvent)
                async def on_comment(event: CommentEvent):
                    with st["lock"]:
                        if st["srt"] and st["start"]:
                            elapsed = max(0, int(time.time() - st["start"]))
                            st["cnt"] += 1
                            nick = getattr(event.user, "nickname", "User")
                            text = clean_emojis(getattr(event, "comment", ""))
                            try:
                                with open(st["srt"], "a", encoding="utf-8") as f:
                                    f.write(
                                        f"{st['cnt']}\n"
                                        f"{fmt_srt_time(elapsed)} --> {fmt_srt_time(elapsed + 4)}\n"
                                        f"[{nick}]: {text}\n\n"
                                    )
                                    f.flush()
                            except Exception:
                                pass
                            ev = {"t": elapsed, "type": "chat", "u": nick, "c": text}
                            _append_jsonl(st["jsonl"], ev)

                @client.on(GiftEvent)
                async def on_gift(event: GiftEvent):
                    with st["lock"]:
                        if st["start"]:
                            if getattr(event.gift, "streakable", False) and not getattr(event, "repeat_end", True):
                                return
                            elapsed = max(0, int(time.time() - st["start"]))
                            nick = getattr(event.user, "nickname", "User")
                            gname = getattr(event.gift, "name", "Gift")
                            cnt = getattr(event, "repeat_count", 1)
                            d_cnt = getattr(event.gift, "diamond_count", 0) * cnt
                            ev = {
                                "t": elapsed,
                                "type": "gift",
                                "u": nick,
                                "c": f"🎁 أرسل {gname} x{cnt}",
                                "d": d_cnt,
                            }
                            _append_jsonl(st["jsonl"], ev)

                @client.on(LinkMicArmiesEvent)
                async def on_pk_points(event: LinkMicArmiesEvent):
                    with st["lock"]:
                        if st["start"] and (time.time() - st["last_pk"] > 4):
                            st["last_pk"] = time.time()
                            elapsed = max(0, int(time.time() - st["start"]))
                            try:
                                items = list(getattr(event, "battle_items", {}).values())
                                if len(items) >= 2:
                                    s1 = getattr(items[0], "total_score", 0)
                                    s2 = getattr(items[1], "total_score", 0)
                                    _append_jsonl(st["jsonl"], {"t": elapsed, "type": "pk", "l": int(s1), "r": int(s2)})
                            except Exception:
                                pass

                @client.on(RoomUserSeqEvent)
                async def on_viewers(event: RoomUserSeqEvent):
                    with st["lock"]:
                        if st["start"] and (time.time() - st["last_stats"] > 12):
                            st["last_stats"] = time.time()
                            elapsed = max(0, int(time.time() - st["start"]))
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
                                _append_jsonl(
                                    st["jsonl"],
                                    {"t": elapsed, "type": "stats", "v": str(v) if v else "", "sup": sups},
                                )

                @client.on(LikeEvent)
                async def on_likes(event: LikeEvent):
                    with st["lock"]:
                        if st["start"] and (time.time() - st["last_likes"] > 15):
                            st["last_likes"] = time.time()
                            elapsed = max(0, int(time.time() - st["start"]))
                            tot = getattr(event, "total_likes", 0)
                            if tot:
                                _append_jsonl(st["jsonl"], {"t": elapsed, "type": "stats", "l": str(tot)})

                loop.run_until_complete(client.start())
            except Exception as exc:
                if not st["stopped"] and not is_stopping_fn():
                    print(f"[chat:{u}] reconnect after {type(exc).__name__}")
            finally:
                if client is not None:
                    try:
                        disc = getattr(client, "disconnect", None)
                        if callable(disc) and not loop.is_closed():
                            loop.run_until_complete(asyncio.wait_for(disc(), timeout=5))
                    except Exception:
                        pass
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                except Exception:
                    pass
                try:
                    loop.close()
                except Exception:
                    pass
                st["chat_loop"] = None
                st["chat_client"] = None
            if not st["stopped"] and not is_stopping_fn():
                time.sleep(15)

    t = threading.Thread(target=run_loop, name=f"chat-{u}", daemon=True)
    st["chat_thread"] = t
    t.start()
    return t
