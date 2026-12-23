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
    elif name in ("sendMessage", "sendPhoto", "sendAnimation", "sendDocument", "editMessageText"):
        chat = params.get("chat_id", 1)
        if name in ("sendMessage", "sendPhoto", "sendAnimation", "sendDocument") and int(chat) in blocked:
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
        if n == 3006: return httpx.Response(200, content=png((5000, 100)))                        # ratio too big for a photo
        if n == 3338: return httpx.Response(200, content=png((740, 12433)))                      # very tall
        return httpx.Response(200, content=png((400, 200)))
    if p == "/info.0.json": n = state["latest"]
    else: n = int(p.strip("/").split("/")[0])
    if n == 404 or n > state["latest"]: return httpx.Response(404)
    d = {"num": n, "title": f"Title <{n}> & co", "alt": f"alt <b>{n}</b>", "img": f"https://imgs.xkcd.com/comics/c{n}.png"}
    if n == 3003:
        d["alt"] = "long alt text " * 130  # ~1800 chars: too long for a caption
    if n == 3004:
        d["alt"] = "x" * 900  # fits a caption, but only if HTML tags aren't counted
    if n != 2992:  # one comic without date info, to check the date line is optional
        d.update(year="2026", month="1", day="5")  # xkcd's dates are unpadded strings
    if n in state["special"]: d["extra_parts"] = {"x": 1}
    if n == 3338: d["extra_parts"] = {"social_preview": "https://imgs.xkcd.com/crop.png"}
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

def sent_to(chat: int, since: int = 0, methods: tuple[str, ...] = ("sendMessage", "sendPhoto", "sendAnimation", "sendDocument")) -> list[tuple[str, dict[str, Any]]]:
    return [(n, p) for n, p in calls[since:] if n in methods and int(p.get("chat_id", 0)) == chat]

def body(params: dict[str, Any]) -> str:
    return str(params.get("text", params.get("caption", "")))

async def main() -> None:
    nested_state = os.path.join(tmp, "missing", "state.json")
    nested_store = Store(nested_state)
    nested_store.save()
    check(os.path.isfile(nested_state), "state persistence creates a missing parent directory")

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
    photos = [1 for n, p in sent_to(1, n0, ("sendPhoto",))]
    check(len(photos) == 10 and len(sent_to(1, n0)) == 10, "admin caught up on 10 comics in 10 photo messages")
    t = sent_to(1, n0)
    expected_caption = "\n".join((
        '2026-01-05 #2991: <a href="https://xkcd.com/2991/">Title &lt;2991&gt; &amp; co</a>',
        "<tg-spoiler>alt &lt;b&gt;2991&lt;/b&gt;</tg-spoiler>",
        '<a href="https://www.explainxkcd.com/wiki/index.php/2991">explain xkcd</a>',
    ))
    check(t[0][1]["caption"] == expected_caption, "date and number/title share the first caption line")
    check(len(sent_to(1, n0)) == 10, "exactly one message per comic")
    check(t[1][1]["caption"] == '#2992: <a href="https://xkcd.com/2992/">Title &lt;2992&gt; &amp; co</a>\n<tg-spoiler>alt &lt;b&gt;2992&lt;/b&gt;</tg-spoiler>\n<a href="https://www.explainxkcd.com/wiki/index.php/2992">explain xkcd</a>', "comic without date info starts with number/title")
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
        check([n for n, p in s] == ["sendMessage"] and "See main site" in body(s[0][1]) and "tg-spoiler" in body(s[0][1]), f"special comic -> one fallback message with alt text for {chat}")
        check('🚨 <a href="https://xkcd.com/3001/">See main site</a> 🚨' in body(s[0][1]), f"'See main site' is flagged with alert emojis for {chat}")
    state["latest"] = 3005; n0 = len(calls)
    await B.check_job(ctx)
    check(len(sent_to(42, n0, ("sendPhoto",))) == 4, "4 normal comics sent as photos (3002-3005)")
    s = sent_to(42, n0)
    check([n for n, p in s] == ["sendPhoto", "sendPhoto", "sendMessage", "sendPhoto", "sendPhoto"], "text too long for a caption -> photo, then a follow-up text message (3003)")
    check("caption" not in s[1][1], "...the photo carries no caption")
    check(body(s[2][1]).startswith('2026-01-05 #3003: <a href="https://xkcd.com/3003/">'), "...the follow-up (the last message, so the chat-list preview) starts with date, number and title")
    check("<tg-spoiler>" in body(s[2][1]) and "explain xkcd" in body(s[2][1]), "...and holds the alt text and explain link")
    check("caption" in s[3][1], "text that fits a caption once HTML tags are discounted stays one captioned photo (3004)")
    state["latest"] = 3006; n0 = len(calls); await B.check_job(ctx)
    s = sent_to(1, n0)
    check([n for n, p in s] == ["sendDocument"] and "#3006" in body(s[0][1]), "extreme aspect ratio -> one captioned file")

    # --- pause / resume
    await feed(msg_update(42, "/pause", name="Bob")); state["latest"] = 3007
    n0 = len(calls); await B.check_job(ctx)
    check(len(sent_to(42, n0)) == 0 and len(sent_to(1, n0)) == 1, "paused user skipped, admin still served")
    await feed(msg_update(42, "/resume")); state["latest"] = 3008
    n0 = len(calls); await B.check_job(ctx)
    check(len(sent_to(42, n0)) == 1, "resumed user gets only comic after resume (3008)")
    check("3008" in body(sent_to(42, n0)[0][1]), "…which is #3008")

    # --- on-demand commands
    n0 = len(calls); await feed(msg_update(42, "/xkcd 927"))
    check(len(sent_to(42, n0)) == 1 and "#927" in body(sent_to(42, n0)[0][1]), "/xkcd 927")
    n0 = len(calls); await feed(msg_update(42, "/xkcd nope"))
    check("Usage" in sent_to(42, n0)[0][1]["text"], "/xkcd bad arg -> usage")
    n0 = len(calls); await feed(msg_update(42, "/xkcd 99999"))
    check("doesn't exist" in sent_to(42, n0)[0][1]["text"], "/xkcd past the latest -> doesn't exist")
    n0 = len(calls); await feed(msg_update(42, "/xkcd 404")); s = sent_to(42, n0)
    check([n for n, p in s] == ["sendMessage"], "#404: one text message, no image")
    check(s[0][1]["text"] == '2008-04-01 #404: <a href="https://xkcd.com/404/">Not Found</a>\nThis comic not found.\n<tg-spoiler>This message intentionally left blank.</tg-spoiler>\n<a href="https://www.explainxkcd.com/wiki/index.php/404">explain xkcd</a>', "#404 includes date and number/title on one line")
    n0 = len(calls); await feed(msg_update(42, "/random")); check(len(sent_to(42, n0)) == 1, "/random")
    picks = iter([404, 404, 77]); real_randint = random.randint; random.randint = lambda a, b: next(picks)
    n0 = len(calls); await feed(msg_update(42, "/random")); random.randint = real_randint
    check("#77" in body(sent_to(42, n0)[0][1]) and len(sent_to(42, n0)) == 1, "/random never picks #404 (re-rolls)")
    n0 = len(calls); await feed(msg_update(42, "/latest")); check("#3008" in body(sent_to(42, n0)[0][1]), "/latest")

    # --- oversized images, social_preview and title overrides
    state["latest"] = 3338; n0 = len(calls); await feed(msg_update(42, "/xkcd 3338"))
    check([n for n, p in sent_to(42, n0)] == ["sendDocument"], "very tall comic with only social_preview -> file")
    state["latest"] = 3008
    n0 = len(calls); await feed(msg_update(42, "/xkcd 880"))
    check('<a href="https://3d.xkcd.com/">' in body(sent_to(42, n0)[0][1]), "#880 title links to 3d.xkcd.com")
    await feed(msg_update(42, "/latest"))  # restore the cursor for the checks below

    # --- /prev and /next step relative to the last comic seen
    n0 = len(calls); await feed(msg_update(42, "/prev"))
    check("#3007" in body(sent_to(42, n0)[0][1]), "/prev -> #3007 (after /latest showed #3008)")
    n0 = len(calls); await feed(msg_update(42, "/next"))
    check("#3008" in body(sent_to(42, n0)[0][1]), "/next -> #3008")
    n0 = len(calls); await feed(msg_update(42, "/next"))
    check(len(sent_to(42, n0)) == 1 and "latest" in sent_to(42, n0)[0][1]["text"], "/next at the latest -> message, no comic")
    await feed(msg_update(42, "/xkcd 405")); n0 = len(calls); await feed(msg_update(42, "/prev"))
    check(body(sent_to(42, n0)[0][1]).startswith("2008-04-01 #404:"), "/prev from #405 -> #404")
    n0 = len(calls); await feed(msg_update(42, "/prev"))
    check("#403" in body(sent_to(42, n0)[0][1]), "/prev from #404 -> #403")
    await feed(msg_update(42, "/xkcd 403")); n0 = len(calls); await feed(msg_update(42, "/next"))
    check(body(sent_to(42, n0)[0][1]).startswith("2008-04-01 #404:"), "/next from #403 -> #404")
    n0 = len(calls); await feed(msg_update(42, "/next"))
    check("#405" in body(sent_to(42, n0)[0][1]), "/next from #404 -> #405")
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
    check(len(sent_to(42, n0)) == 1, "browsing user still receives the pushed comic")
    check(B.store.users[42].get("cursor") == 1, "push leaves a browsing user's /next position alone")
    check(B.store.users[1].get("cursor") == 3009, "push moves the position of a user who is up to date")
    n0 = len(calls); await feed(msg_update(42, "/next"))
    check("#2: " in body(sent_to(42, n0)[0][1]), "browsing user's /next continues from where they were (#2)")
    n0 = len(calls); await feed(msg_update(1, "/prev", name="Yossi", username="y"))
    check("#3008: " in body(sent_to(1, n0)[0][1]), "up-to-date user's /prev goes to the comic before the pushed one")

    # remove via /users button
    await feed(cb_update(1, "ur:42:0")); check(B.store.users[42]["status"] == "rejected", "admin removes user via /users")
    state["latest"] = 3010; n0 = len(calls); await B.check_job(ctx)
    check(len(sent_to(42, n0)) == 0, "removed user gets nothing")
    n0 = len(calls); await feed(msg_update(42, "/latest")); check(len(calls) == n0, "removed user silently ignored")

    # --- rejection flow for second stranger
    await feed(msg_update(43, "hello", name="Eve", username=None))
    await feed(cb_update(1, "r:43")); check(B.store.users[43]["status"] == "rejected", "reject works")
    n0 = len(calls); await feed(msg_update(43, "pls")); check(len(calls) == n0, "rejected user can't re-trigger notification")

    # --- blocked-bot handling
    await feed(cb_update(1, "ua:42:0"))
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

    # --- /users stays within Telegram's limits with lots of users, and pages through everyone
    for i in range(25):
        B.store.users[5000 + i] = {"name": f"User {i}", "username": None, "status": "rejected", "active": True, "paused": False, "last_sent": None}
    B.store.users[9999] = {"name": "Pending Pat", "username": None, "status": "pending", "active": True, "paused": False, "last_sent": None}
    seen: set[int] = set()
    page = 0
    while True:
        text, kb = B.render_users(page)
        assert kb is not None
        buttons = [b for row in kb.inline_keyboard for b in row]
        check(len(buttons) <= 100 and len(text) < 4096, f"/users page {page}: {len(buttons)} buttons, {len(text)} chars (within limits)")
        data = [str(b.callback_data) for b in buttons]
        seen |= {int(c.split(":")[1]) for c in data if c.split(":")[0] in ("ua", "ur")}
        later = [int(c.split(":")[1]) for c in data if c.startswith("up:") and int(c.split(":")[1]) > page]
        if page == 0:
            check("Pending Pat" in text, "pending requests are listed on the first page")
        if not later:
            break
        page = later[0]
    check(seen == {uid for uid in B.store.users if uid != 1}, "every user is reachable through some page of /users")
    n0 = len(calls); await feed(msg_update(1, "/users", name="Yossi", username="y"))
    check("page 1/" in sent_to(1, n0)[0][1]["text"], "/users command shows page 1")
    n0 = len(calls); await feed(cb_update(1, "up:1"))
    check(any(n == "editMessageText" and "page 2/" in p["text"] for n, p in calls[n0:]), "paging button edits the list to page 2")
    for uid in [u for u in B.store.users if u >= 5000]:
        del B.store.users[uid]

    # --- persistence
    s2 = Store(os.environ["STATE_FILE"])
    check(s2.users[1]["last_sent"] == 3011 and s2.users[42]["status"] == "approved", "state persisted to disk")
    await app.shutdown()
    print(f"\nALL {ok_count} CHECKS PASSED")

asyncio.run(main())
