"""End-to-end simulation: drives the real handlers with a fake Telegram HTTP layer
and a mocked xkcd, no network needed. Run from anywhere:

    python tests/test_sim.py

CI runs this inside the freshly built Docker image before publishing it.
"""
import asyncio, io, json, os, random, sys, tempfile, types
from typing import Any
from PIL import Image as PILImage
import httpx

tmp = tempfile.mkdtemp()
os.environ.update(BOT_TOKEN="123:SECRETTOKEN", ADMIN_CHAT_ID="1",
                  STATE_FILE=f"{tmp}/state.json", HEARTBEAT_FILE=f"{tmp}/hb",
                  ALERT_AFTER_FAILURES="3")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from telegram import Update
from telegram.request import HTTPXRequest, RequestData
import bot as B
from store import Store

# ---------------- fake Telegram ----------------
calls: list[tuple[str, dict[str, Any]]] = []  # (method, params)
blocked: set[int] = set()  # chat ids that "blocked the bot"
msg_id = [100]

async def fake_do_request(self: HTTPXRequest, url: str, method: str, request_data: RequestData | None = None, **kw: Any) -> tuple[int, bytes]:
    name = url.rsplit("/", 1)[-1]
    params: dict[str, Any] = dict(request_data.parameters) if request_data else {}
    calls.append((name, params))
    if name == "getMe":
        res: Any = {"id": 999, "is_bot": True, "first_name": "T", "username": "xkcd_test_bot"}
    elif name in ("sendMessage", "sendPhoto", "sendAnimation", "editMessageText"):
        chat = params.get("chat_id", 1)
        if name == "sendMessage" and int(chat) in blocked:
            return 403, json.dumps({"ok": False, "error_code": 403,
                          "description": "Forbidden: bot was blocked by the user"}).encode()
        msg_id[0] += 1
        res = {"message_id": msg_id[0], "date": 1700000000, "chat": {"id": int(chat), "type": "private"}, "text": params.get("text", "")}
    else:
        res = True
    return 200, json.dumps({"ok": True, "result": res}).encode()
HTTPXRequest.do_request = fake_do_request  # type: ignore[assignment]

# ---------------- fake xkcd ----------------
state: dict[str, Any] = {"latest": 3000, "down": False, "special": set()}
def png(size: tuple[int, int], mode: str = "RGB", color: Any = "white") -> bytes:
    b = io.BytesIO(); PILImage.new(mode, size, color).save(b, "PNG"); return b.getvalue()
def handler(request: httpx.Request) -> httpx.Response:
    if state["down"]: return httpx.Response(500)
    p = request.url.path
    if request.url.host == "imgs.xkcd.com":
        n = int(p.split("c")[-1].split(".")[0])
        if n == 3005: return httpx.Response(200, content=png((300, 100), "RGBA", (0, 0, 0, 0)))   # transparent
        if n == 3006: return httpx.Response(200, content=png((5000, 100)))                        # ratio too big
        return httpx.Response(200, content=png((400, 200)))
    if p == "/info.0.json": n = state["latest"]
    else: n = int(p.strip("/").split("/")[0])
    if n == 404 or n > state["latest"]: return httpx.Response(404)
    d = {"num": n, "title": f"Title <{n}> & co", "alt": f"alt <b>{n}</b>", "img": f"https://imgs.xkcd.com/comics/c{n}.png"}
    if n != 2992:  # one comic without date info, to check the date line is optional
        d.update(year="2026", month="1", day="5")  # xkcd's dates are unpadded strings
    if n in state["special"]: d["extra_parts"] = {"x": 1}
    return httpx.Response(200, json=d)

# ---------------- helpers ----------------
def msg_update(uid: int, text: str, name: str = "Bob", username: str | None = "bob", uid_update: list[int] = [0]) -> dict[str, Any]:
    uid_update[0] += 1
    ents = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}] if text.startswith("/") else []
    return {"update_id": uid_update[0], "message": {"message_id": uid_update[0], "date": 1700000000,
        "chat": {"id": uid, "type": "private", "first_name": name},
        "from": {"id": uid, "is_bot": False, "first_name": name, "username": username},
        "text": text, "entities": ents}}
def cb_update(uid: int, data: str, uid_update: list[int] = [1000]) -> dict[str, Any]:
    uid_update[0] += 1
    return {"update_id": uid_update[0], "callback_query": {"id": f"cb{uid_update[0]}", "chat_instance": "x",
        "from": {"id": uid, "is_bot": False, "first_name": "A"}, "data": data,
        "message": {"message_id": 5, "date": 1700000000, "chat": {"id": uid, "type": "private"}, "text": "x"}}}

ok_count = 0
def check(cond: bool, label: str) -> None:
    global ok_count
    print(("PASS " if cond else "FAIL ") + label)
    if not cond: sys.exit(1)
    ok_count += 1

def sent_to(chat: int, since: int = 0, methods: tuple[str, ...] = ("sendMessage", "sendPhoto", "sendAnimation")) -> list[tuple[str, dict[str, Any]]]:
    return [(n, p) for n, p in calls[since:] if n in methods and int(p.get("chat_id", 0)) == chat]

async def main() -> None:
    app = B.build_app()  # no state file: a fresh install
    B.xk.http = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    await app.initialize()
    assert app.post_init is not None
    await app.post_init(app)
    ctx: Any = types.SimpleNamespace(bot=app.bot)  # stands in for a CallbackContext
    async def feed(d: dict[str, Any]) -> None:
        await app.process_update(Update.de_json(d, app.bot))


    n0 = len(calls); await B.check_job(ctx)
    check(len(sent_to(1, n0)) == 0 and B.store.users[1]["last_sent"] == 3000, "fresh install: admin seeded at the latest comic, nothing sent")
    B.store.users[1]["last_sent"] = 2990; B.store.save()  # now pretend the bot was down for 10 comics

    # --- catch-up delivery of 2991..3000 to admin
    n0 = len(calls)
    await B.check_job(ctx)
    texts = [p.get("text") for n, p in sent_to(1, n0, ("sendMessage",))]
    photos = [1 for n, p in sent_to(1, n0, ("sendPhoto",))]
    check(len(photos) == 10 and len(texts) == 20, "admin caught up on 10 comics (20 text msgs + 10 photos)")
    # first comic: order title, photo, alt, explain
    seq = [n for n, p in sent_to(1, n0)][:3]
    check(seq == ["sendMessage", "sendPhoto", "sendMessage"], f"message order {seq}")
    t = sent_to(1, n0)
    check(t[0][1]["text"] == '#2991\n<a href="https://xkcd.com/2991/">Title &lt;2991&gt; &amp; co</a>\n2026-01-05\n<a href="https://www.explainxkcd.com/wiki/index.php/2991">explain xkcd</a>', "message 1: #number / linked title (escaped) / date / explainxkcd link, one per line")
    check(t[2][1]["text"] == "<tg-spoiler>alt &lt;b&gt;2991&lt;/b&gt;</tg-spoiler>", "alt text in spoiler, escaped")
    check(len(sent_to(1, n0)) == 30, "exactly 3 messages per comic (no separate explain message)")
    check(t[3][1]["text"] == '#2992\n<a href="https://xkcd.com/2992/">Title &lt;2992&gt; &amp; co</a>\n<a href="https://www.explainxkcd.com/wiki/index.php/2992">explain xkcd</a>', "comic without date info: the date line is simply omitted")
    check(t[0][1].get("parse_mode") == "HTML", "parse_mode HTML")
    allmsgs = sent_to(1, n0, ("sendMessage",))
    check(all(json.loads(p["link_preview_options"])["is_disabled"] if isinstance(p.get("link_preview_options"), str) else p["link_preview_options"]["is_disabled"] for n, p in allmsgs), "link previews disabled on every text message")
    check(os.path.exists(os.environ["HEARTBEAT_FILE"]), "heartbeat file touched")
    check(B.store.users[1]["cursor"] == 3000, "cursor follows pushed comics")

    # --- stranger flow
    n0 = len(calls)
    await feed(msg_update(42, "/start hello <i>there</i>"))
    check(len(sent_to(42, n0)) == 1, "stranger got one 'waiting' reply")
    adm = sent_to(1, n0)
    check(len(adm) == 1 and "New access request" in adm[0][1]["text"] and "Bob" in adm[0][1]["text"], "admin notified with name")
    check("&lt;i&gt;there" in adm[0][1]["text"], "stranger's message escaped in notification")
    kb = adm[0][1]["reply_markup"]; kb = json.loads(kb) if isinstance(kb, str) else kb
    check([b["callback_data"] for b in kb["inline_keyboard"][0]] == ["a:42", "r:42"], "approve/reject buttons")
    n1 = len(calls)
    await feed(msg_update(42, "/latest")); await feed(msg_update(42, "hi again"))
    check(len(calls) == n1, "pending user ignored silently (no spam, no commands)")
    # non-admin can't press admin buttons
    await feed(cb_update(77, "a:42"))
    check(B.store.users[42]["status"] == "pending", "random user can't approve")

    # --- approve
    n0 = len(calls)
    await feed(cb_update(1, "a:42"))
    check(B.store.users[42]["status"] == "approved" and B.store.users[42]["last_sent"] == 3000, "approved, starts from latest (3000)")
    check(any("You're in" in p.get("text", "") for n, p in sent_to(42, n0)), "user welcomed")
    check(any(n == "editMessageText" for n, p in calls[n0:]), "admin's request message edited")

    # --- new comic goes to both; special + transparent + huge handled
    state["latest"] = 3001; state["special"].add(3001)
    n0 = len(calls); await B.check_job(ctx)
    for chat in (1, 42):
        s = sent_to(chat, n0)
        check([n for n, p in s] == ["sendMessage", "sendMessage", "sendMessage"] and "See main site" in s[1][1]["text"], f"special comic -> 'See main site' for {chat}")
    state["latest"] = 3005; n0 = len(calls)
    await B.check_job(ctx)
    check(len(sent_to(42, n0, ("sendPhoto",))) == 4, "4 normal comics sent as photos (3002-3005)")
    state["latest"] = 3006; n0 = len(calls); await B.check_job(ctx)
    check("See main site" in sent_to(1, n0)[1][1]["text"], "extreme aspect ratio -> 'See main site'")

    # --- pause / resume
    await feed(msg_update(42, "/pause", name="Bob")); state["latest"] = 3007
    n0 = len(calls); await B.check_job(ctx)
    check(len(sent_to(42, n0)) == 0 and len(sent_to(1, n0)) == 3, "paused user skipped, admin still served")
    await feed(msg_update(42, "/resume")); state["latest"] = 3008
    n0 = len(calls); await B.check_job(ctx)
    check(len(sent_to(42, n0)) == 3, "resumed user gets only comic after resume (3008)")
    check("3008" in sent_to(42, n0)[0][1]["text"], "…which is #3008")

    # --- on-demand commands
    n0 = len(calls); await feed(msg_update(42, "/xkcd 927"))
    check(len(sent_to(42, n0)) == 3 and "#927" in sent_to(42, n0)[0][1]["text"], "/xkcd 927")
    n0 = len(calls); await feed(msg_update(42, "/xkcd nope"))
    check("Usage" in sent_to(42, n0)[0][1]["text"], "/xkcd bad arg -> usage")
    n0 = len(calls); await feed(msg_update(42, "/xkcd 99999"))
    check("doesn't exist" in sent_to(42, n0)[0][1]["text"], "/xkcd past the latest -> doesn't exist")
    n0 = len(calls); await feed(msg_update(42, "/xkcd 404")); s = sent_to(42, n0)
    check([n for n, p in s] == ["sendMessage"] * 3, "#404: three text messages, no image")
    check(s[0][1]["text"] == '#404\n<a href="https://xkcd.com/404/">Not Found</a>\n2008-04-01\n<a href="https://www.explainxkcd.com/wiki/index.php/404">explain xkcd</a>', "#404: #404 / Not Found / 2008-04-01 / explain xkcd link")
    check(s[1][1]["text"] == "This comic not found.", "#404: 'This comic not found.' instead of an image")
    check(s[2][1]["text"] == "<tg-spoiler>This message intentionally left blank.</tg-spoiler>", "#404: blank-message alt text")
    n0 = len(calls); await feed(msg_update(42, "/random")); check(len(sent_to(42, n0)) == 3, "/random")
    picks = iter([404, 404, 77]); real_randint = random.randint; random.randint = lambda a, b: next(picks)
    n0 = len(calls); await feed(msg_update(42, "/random")); random.randint = real_randint
    check("#77" in sent_to(42, n0)[0][1]["text"] and len(sent_to(42, n0)) == 3, "/random never picks #404 (re-rolls)")
    n0 = len(calls); await feed(msg_update(42, "/latest")); check("#3008" in sent_to(42, n0)[0][1]["text"], "/latest")

    # --- /prev and /next step relative to the last comic seen
    n0 = len(calls); await feed(msg_update(42, "/prev"))
    check("#3007" in sent_to(42, n0)[0][1]["text"], "/prev -> #3007 (after /latest showed #3008)")
    n0 = len(calls); await feed(msg_update(42, "/next"))
    check("#3008" in sent_to(42, n0)[0][1]["text"], "/next -> #3008")
    n0 = len(calls); await feed(msg_update(42, "/next"))
    check(len(sent_to(42, n0)) == 1 and "latest" in sent_to(42, n0)[0][1]["text"], "/next at the latest -> message, no comic")
    await feed(msg_update(42, "/xkcd 405")); n0 = len(calls); await feed(msg_update(42, "/prev"))
    check(sent_to(42, n0)[0][1]["text"].startswith("#404\n"), "/prev from #405 -> #404")
    n0 = len(calls); await feed(msg_update(42, "/prev"))
    check("#403" in sent_to(42, n0)[0][1]["text"], "/prev from #404 -> #403")
    await feed(msg_update(42, "/xkcd 403")); n0 = len(calls); await feed(msg_update(42, "/next"))
    check(sent_to(42, n0)[0][1]["text"].startswith("#404\n"), "/next from #403 -> #404")
    n0 = len(calls); await feed(msg_update(42, "/next"))
    check("#405" in sent_to(42, n0)[0][1]["text"], "/next from #404 -> #405")
    await feed(msg_update(42, "/xkcd 1")); n0 = len(calls); await feed(msg_update(42, "/prev"))
    check("first" in sent_to(42, n0)[0][1]["text"], "/prev at #1 -> message")

    # --- admin-only commands
    n0 = len(calls); await feed(msg_update(42, "/users")); check("Admin only" in sent_to(42, n0)[0][1]["text"], "/users denied to non-admin")
    n0 = len(calls); await feed(msg_update(1, "/users", name="Yossi", username="y"))
    check("Bob" in sent_to(1, n0)[0][1]["text"], "/users lists Bob")
    n0 = len(calls); await feed(msg_update(1, "/status")); check("Latest comic seen: 3008" in sent_to(1, n0)[0][1]["text"], "/status")
    check("(just now)" in sent_to(1, n0)[0][1]["text"], "/status shows how long ago the last check was")
    from datetime import datetime, timedelta, timezone
    for delta, expect in [(timedelta(minutes=1), "1 minute ago"), (timedelta(minutes=12), "12 minutes ago"),
                          (timedelta(hours=1, minutes=5), "1 hour ago"), (timedelta(hours=5), "5 hours ago"),
                          (timedelta(days=3), "3 days ago")]:
        check(B.ago(datetime.now(timezone.utc) - delta) == expect, f"ago() -> {expect}")
    # --- a pushed comic must not take a browsing user's place away
    state["latest"] = 3009; n0 = len(calls); await B.check_job(ctx)
    check(len(sent_to(42, n0)) == 3, "browsing user still receives the pushed comic")
    check(B.store.users[42].get("cursor") == 1, "push leaves a browsing user's /next position alone")
    check(B.store.users[1].get("cursor") == 3009, "push moves the position of a user who is up to date")
    n0 = len(calls); await feed(msg_update(42, "/next"))
    check(sent_to(42, n0)[0][1]["text"].startswith("#2\n"), "browsing user's /next continues from where they were (#2)")
    n0 = len(calls); await feed(msg_update(1, "/prev", name="Yossi", username="y"))
    check(sent_to(1, n0)[0][1]["text"].startswith("#3008\n"), "up-to-date user's /prev goes to the comic before the pushed one")

    # remove via /users button
    await feed(cb_update(1, "ur:42")); check(B.store.users[42]["status"] == "rejected", "admin removes user via /users")
    state["latest"] = 3010; n0 = len(calls); await B.check_job(ctx)
    check(len(sent_to(42, n0)) == 0, "removed user gets nothing")
    n0 = len(calls); await feed(msg_update(42, "/latest")); check(len(calls) == n0, "removed user silently ignored")

    # --- rejection flow for second stranger
    await feed(msg_update(43, "hello", name="Eve", username=None))
    await feed(cb_update(1, "r:43")); check(B.store.users[43]["status"] == "rejected", "reject works")
    n0 = len(calls); await feed(msg_update(43, "pls")); check(len(calls) == n0, "rejected user can't re-trigger notification")

    # --- blocked-bot handling
    await feed(cb_update(1, "ua:42"))
    blocked.add(42); state["latest"] = 3011; n0 = len(calls); await B.check_job(ctx)
    check(B.store.users[42]["active"] is False, "403 -> user marked inactive")
    check(any("blocked the bot" in p.get("text", "") for n, p in sent_to(1, n0)), "admin told about the block")
    blocked.clear()
    await feed(msg_update(42, "/help")); check(B.store.users[42]["active"] is True, "user reactivated when they message again")

    # --- failure alerting
    state["down"] = True
    n0 = len(calls)
    await B.check_job(ctx); await B.check_job(ctx)
    check(not any("trouble" in p.get("text", "") for n, p in sent_to(1, n0)), "no alert after 2 failures")
    await B.check_job(ctx)
    alerts = [p["text"] for n, p in sent_to(1, n0) if "trouble" in p.get("text", "")]
    check(len(alerts) == 1, "alert after 3 consecutive failures")
    await B.check_job(ctx); await B.check_job(ctx)
    check(len([1 for n, p in sent_to(1, n0) if "trouble" in p.get("text", "")]) == 1, "no repeat alerts")
    check("SECRETTOKEN" not in json.dumps(calls), "token never appears in outgoing messages")
    state["down"] = False; n0 = len(calls); await B.check_job(ctx)
    check(any("recovered" in p.get("text", "") for n, p in sent_to(1, n0)), "recovery message")
    check(B.health.consecutive_failures == 0, "failure counter reset")

    # --- persistence
    s2 = Store(os.environ["STATE_FILE"])
    check(s2.users[1]["last_sent"] == 3011 and s2.users[42]["status"] == "approved", "state persisted to disk")
    await app.shutdown()
    print(f"\nALL {ok_count} CHECKS PASSED")

asyncio.run(main())
