#!/usr/bin/env python3
"""xkcd -> Telegram bot.

* Checks xkcd periodically and posts each new comic to every approved user.
* Strangers who message the bot are held as "pending"; the admin gets a
  notification with Approve / Reject buttons.
* Approved users can use /latest, /random, /xkcd N, /pause, /resume.
* Admin also gets /users and /status, and is alerted if checks keep failing.

Config is via environment variables, see the CONFIG section.
"""

import html
import logging
import os
import pathlib
import random
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    TypeHandler,
)

from store import APPROVED, PENDING, REJECTED, Store, UserRecord, deliverable
from xkcd import NOT_FOUND_NUM, Comic, XkcdClient, send_comic, with_retry

# ---------------------------------------------------------------- CONFIG ----

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
# Your numeric Telegram user id.
ADMIN_ID = int(os.environ.get("ADMIN_CHAT_ID") or 0)
# xkcd publishes Mon/Wed/Fri, so checking every 30 min is plenty.
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL_SECONDS", "1800"))
STATE_FILE = os.environ.get("STATE_FILE", "/data/state.json")
# Touched after every check cycle; healthcheck.py looks at its age.
HEARTBEAT_FILE = os.environ.get("HEARTBEAT_FILE", "/tmp/heartbeat")
# Alert the admin after this many consecutive failed checks.
ALERT_AFTER_FAILURES = int(os.environ.get("ALERT_AFTER_FAILURES", "3"))
# First run only: how many of the latest comics to send the admin. 0 = none.
INITIAL_BACKFILL = int(os.environ.get("INITIAL_BACKFILL", "0"))
# Comma-separated comic numbers that should always be "see main site".
MAIN_SITE_ONLY = {int(x) for x in os.environ.get("MAIN_SITE_ONLY", "").split(",") if x.strip()}
# Ignore new access requests beyond this many unanswered ones (flood guard).
MAX_PENDING = 20

# ------------------------------------------------------------------------------

log = logging.getLogger("xkcd-bot")

# Both are created in build_app().
store: Store
xk: XkcdClient

App = Application[Any, Any, Any, Any, Any, Any]


class Health:
    consecutive_failures: int = 0
    alerted: bool = False
    last_error: str | None = None
    last_ok: datetime | None = None  # last fully successful check
    last_error_alert: float = 0.0  # monotonic time of last error-handler alert


health = Health()


# ----------------------------------------------------------------- helpers ----


def esc(s: str | None) -> str:
    return html.escape(s or "")


def redact(text: str) -> str:
    return text.replace(BOT_TOKEN, "***") if BOT_TOKEN else text


def user_label(uid: int, rec: UserRecord) -> str:
    name = esc(rec.get("name") or str(uid))
    handle = f" (@{esc(rec['username'])})" if rec.get("username") else ""
    return f'<a href="tg://user?id={uid}">{name}</a>{handle}'


def ago(dt: datetime) -> str:
    """'just now', '5 minutes ago', '3 hours ago', '2 days ago'."""
    secs = int((datetime.now(timezone.utc) - dt).total_seconds())
    if secs < 60:
        return "just now"
    mins = secs // 60
    if mins < 60:
        return f"{mins} minute{'s' if mins != 1 else ''} ago"
    hours = mins // 60
    if hours < 48:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    return f"{hours // 24} days ago"


def msg_of(update: Update) -> Message:
    """The message to reply to. The access gate guarantees there is one."""
    message = update.effective_message
    assert message is not None
    return message


def uid_of(update: Update) -> int:
    """The sender's user id. The access gate guarantees there is a user."""
    user = update.effective_user
    assert user is not None
    return user.id


def touch_heartbeat() -> None:
    try:
        pathlib.Path(HEARTBEAT_FILE).touch()
    except OSError:
        log.warning("couldn't touch heartbeat file %s", HEARTBEAT_FILE)


async def notify_admin(bot: Bot, text: str, **kwargs: Any) -> None:
    try:
        await with_retry(bot.send_message, ADMIN_ID, text, **kwargs)
    except Exception:
        log.exception("couldn't notify admin")


# -------------------------------------------------------------- access gate ----


async def gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every other handler. Lets the admin and approved users
    through; everyone else is stopped here (and, if new, reported to the admin)."""
    chat, user = update.effective_chat, update.effective_user
    if user is None or chat is None or chat.type != "private":
        raise ApplicationHandlerStop

    uid = user.id
    rec = store.users.get(uid)

    if uid == ADMIN_ID or (rec and rec["status"] == APPROVED):
        if rec is not None:
            changed = False
            if not rec.get("active", True):  # they blocked the bot earlier, now they're back
                rec["active"] = True
                changed = True
            if rec.get("name") != user.full_name or rec.get("username") != user.username:
                rec["name"], rec["username"] = user.full_name, user.username
                changed = True
            if changed:
                store.save()
        return  # allowed

    if update.callback_query:
        await update.callback_query.answer()
        raise ApplicationHandlerStop

    # Known pending/rejected users, and floods of new ones, are ignored silently.
    if rec is not None or store.pending_count() >= MAX_PENDING:
        raise ApplicationHandlerStop

    # A new stranger: record them, tell them to wait, ask the admin.
    rec = store.add_pending(uid, user.full_name, user.username)
    first_text = (update.message.text or "") if update.message else ""
    try:
        await msg_of(update).reply_text(
            "Hi! This is a private bot. I've asked its owner whether you can join. "
            "You'll get a message here if you're approved."
        )
    except Exception:
        log.exception("couldn't reply to new user %s", uid)

    text = f"🔔 <b>New access request</b>\n{user_label(uid, rec)}\nID: <code>{uid}</code>"
    if first_text:
        text += f"\nMessage: <i>{esc(first_text[:200])}</i>"
    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Approve", callback_data=f"a:{uid}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"r:{uid}"),
        ]]
    )
    await notify_admin(ctx.bot, text, reply_markup=kb)
    raise ApplicationHandlerStop


async def set_status(bot: Bot, uid: int, status: str) -> None:
    rec = store.users[uid]
    newly_approved = status == APPROVED and rec["status"] != APPROVED
    rec["status"] = status
    if newly_approved:
        rec["active"] = True
        rec["paused"] = False
        rec["last_sent"] = store.latest_seen  # only comics from now on
    store.save()
    if newly_approved:
        try:
            await with_retry(
                bot.send_message,
                uid,
                "✅ You're in! New xkcd comics will show up here as they're published.\n\n" + HELP_TEXT,
            )
        except Forbidden:
            rec["active"] = False
            store.save()
        except Exception:
            log.exception("couldn't welcome user %s", uid)


# Telegram allows at most ~100 inline buttons and 4096 characters per message,
# so the /users list is paged.
USERS_PER_PAGE = 8
_STATUS_ORDER = {PENDING: 0, APPROVED: 1, REJECTED: 2}


def render_users(page: int = 0) -> tuple[str, InlineKeyboardMarkup | None]:
    # Pending requests first, since those are the ones that need action.
    others = sorted(
        ((uid, rec) for uid, rec in store.users.items() if uid != ADMIN_ID),
        key=lambda item: _STATUS_ORDER.get(item[1]["status"], 3),
    )
    if not others:
        return "<b>Users</b>\nNo one else has asked for access yet.", None

    pages = (len(others) + USERS_PER_PAGE - 1) // USERS_PER_PAGE
    page = max(0, min(page, pages - 1))
    counts = {s: sum(1 for _, r in others if r["status"] == s) for s in _STATUS_ORDER}
    header = (
        f"<b>Users</b>: {counts[APPROVED]} approved, {counts[PENDING]} pending, {counts[REJECTED]} rejected"
        + (f" (page {page + 1}/{pages})" if pages > 1 else "")
    )
    lines = [header, "You (admin)"]
    rows: list[list[InlineKeyboardButton]] = []
    for uid, rec in others[page * USERS_PER_PAGE : (page + 1) * USERS_PER_PAGE]:
        status = rec["status"]
        if status == APPROVED:
            desc = "approved"
            if rec.get("paused"):
                desc += ", paused"
            if not rec.get("active", True):
                desc += ", blocked the bot"
        else:
            desc = "waiting for approval" if status == PENDING else "rejected"
        lines.append(f"• {user_label(uid, rec)} - {desc}")
        short = (rec.get("name") or str(uid))[:20]
        if status == APPROVED:
            rows.append([InlineKeyboardButton(f"🚫 Remove {short}", callback_data=f"ur:{uid}:{page}")])
        else:
            rows.append([InlineKeyboardButton(f"✅ Approve {short}", callback_data=f"ua:{uid}:{page}")])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"up:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Next ▶", callback_data=f"up:{page + 1}"))
    if nav:
        rows.append(nav)
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def edit_or_ignore(q: CallbackQuery, text: str, kb: InlineKeyboardMarkup | None) -> None:
    try:
        await q.edit_message_text(text, reply_markup=kb)
    except BadRequest:
        pass  # e.g. "message is not modified" on a double tap


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    assert q is not None and q.data is not None
    if q.from_user.id != ADMIN_ID:
        await q.answer()
        return
    # Callback data: a:UID / r:UID (access-request buttons),
    # ua:UID:PAGE / ur:UID:PAGE (user-list buttons), up:PAGE (list paging).
    action, *args = q.data.split(":")

    if action == "up":
        text, kb = render_users(int(args[0]))
        await q.answer()
        await edit_or_ignore(q, text, kb)
        return

    uid = int(args[0])
    rec = store.users.get(uid)
    if rec is None or uid == ADMIN_ID:
        await q.answer("Unknown user")
        return

    approve = action in ("a", "ua")
    await set_status(ctx.bot, uid, APPROVED if approve else REJECTED)
    await q.answer("Approved" if approve else "Rejected")

    if action.startswith("u"):  # came from the /users list: refresh the page it was on
        text, kb = render_users(int(args[1]))
    else:  # came from an access-request notification: show the outcome
        text, kb = f"{'✅ Approved' if approve else '❌ Rejected'}: {user_label(uid, rec)}", None
    await edit_or_ignore(q, text, kb)


# ---------------------------------------------------------------- commands ----

HELP_TEXT = (
    "/latest - the newest comic\n"
    "/random - a random comic\n"
    "/xkcd 927 - a specific comic\n"
    "/prev, /next - step back/forward from the last comic you saw\n"
    "/pause - stop new-comic notifications\n"
    "/resume - turn them back on"
)
ADMIN_HELP_TEXT = "\n/users - manage who has access\n/status - bot health"


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = HELP_TEXT + (ADMIN_HELP_TEXT if uid_of(update) == ADMIN_ID else "")
    await msg_of(update).reply_text(text)


async def deliver(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    getter: Callable[[], Awaitable[Comic | None]],
) -> None:
    """Fetch a comic with `getter` and send it to whoever asked."""
    try:
        comic = await getter()
        if comic is None:
            await msg_of(update).reply_text("That comic doesn't exist.")
            return
        await send_comic(ctx.bot, msg_of(update).chat_id, comic)
        rec = store.users.get(uid_of(update))
        if rec is not None:
            rec["cursor"] = comic.num  # for /prev and /next
            store.save()
    except Exception:
        log.exception("on-demand comic failed")
        await msg_of(update).reply_text("Couldn't fetch that right now, try again in a bit.")


async def cmd_latest(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await deliver(update, ctx, lambda: xk.get_comic(None))


async def cmd_random(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    async def pick() -> Comic | None:
        latest = await xk.latest_num()
        while True:
            num = random.randint(1, latest)
            if num != NOT_FOUND_NUM:  # #404 is reachable via /xkcd, /next, /prev, but never random
                return await xk.get_comic(num)

    await deliver(update, ctx, pick)


async def cmd_xkcd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    arg = (ctx.args[0] if ctx.args else "").lstrip("#")
    if not arg.isdigit() or int(arg) < 1:
        await msg_of(update).reply_text("Usage: /xkcd 927")
        return
    await deliver(update, ctx, lambda: xk.get_comic(int(arg)))


async def step(update: Update, ctx: ContextTypes.DEFAULT_TYPE, direction: int) -> None:
    """/prev and /next: move relative to the last comic this user saw."""
    msg = msg_of(update)
    rec = store.users[uid_of(update)]
    try:
        latest = await xk.latest_num()
    except Exception:
        log.exception("couldn't fetch latest for /next|/prev")
        await msg.reply_text("Couldn't reach xkcd right now, try again in a bit.")
        return
    num = (rec.get("cursor") or latest) + direction
    if num > latest:
        await msg.reply_text("You're already at the latest comic.")
    elif num < 1:
        await msg.reply_text("That's the very first comic.")
    else:
        await deliver(update, ctx, lambda: xk.get_comic(num))


async def cmd_next(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await step(update, ctx, +1)


async def cmd_prev(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await step(update, ctx, -1)


async def cmd_pause(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    rec = store.users[uid_of(update)]
    rec["paused"] = True
    store.save()
    await msg_of(update).reply_text("⏸ Paused. Send /resume to get new comics again.")


async def cmd_resume(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    rec = store.users[uid_of(update)]
    rec["paused"] = False
    if store.latest_seen is not None:
        rec["last_sent"] = store.latest_seen  # skip whatever came out while paused
    store.save()
    await msg_of(update).reply_text(
        "▶️ Resumed. You'll get the next new comic when it's published. "
        "(Anything released while paused is skipped; use /xkcd N to catch up.)"
    )


async def cmd_users(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if uid_of(update) != ADMIN_ID:
        await msg_of(update).reply_text("Admin only.")
        return
    text, kb = render_users()
    await msg_of(update).reply_text(text, reply_markup=kb)


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if uid_of(update) != ADMIN_ID:
        await msg_of(update).reply_text("Admin only.")
        return
    recs = list(store.users.values())
    approved = [r for r in recs if r["status"] == APPROVED]
    lines = [
        "<b>Status</b>",
        f"Latest comic seen: {store.latest_seen}",
        f"Users: {len(approved)} approved ({sum(1 for r in approved if r.get('paused'))} paused), "
        f"{sum(1 for r in recs if r['status'] == PENDING)} pending, "
        f"{sum(1 for r in recs if r['status'] == REJECTED)} rejected",
    ]
    if health.last_ok:
        lines.append(f"Last successful check: {health.last_ok:%Y-%m-%d %H:%M} UTC ({ago(health.last_ok)})")
    else:
        lines.append("No successful check yet since startup")
    if health.consecutive_failures:
        lines.append(f"⚠️ {health.consecutive_failures} failed check(s) in a row")
        lines.append(f"Last error: <code>{esc(redact(str(health.last_error))[:300])}</code>")
    await msg_of(update).reply_text("\n".join(lines))


# ------------------------------------------------------- scheduled checking ----


async def run_check(bot: Bot) -> list[str]:
    """One pass: deliver any comics each user hasn't received. Returns a list of
    error strings (empty = fully successful)."""
    try:
        latest = await xk.latest_num()
    except Exception as e:
        log.warning("couldn't reach xkcd: %r", e)
        return [f"couldn't reach xkcd: {e!r}"]

    store.latest_seen = latest
    store.save()

    errors: list[str] = []
    cache: dict[int, Comic | None] = {}  # shared across users this cycle
    for uid, rec in list(store.users.items()):
        if not deliverable(rec):
            continue
        last = rec["last_sent"]
        if last is None:  # first run for this user
            backlog = INITIAL_BACKFILL if uid == ADMIN_ID else 0
            last = max(0, latest - backlog)
            rec["last_sent"] = last
            store.save()
            log.info("seeded user %s at #%s", uid, last)
        try:
            for num in range(last + 1, latest + 1):
                if not deliverable(rec):  # paused/removed mid-delivery
                    break
                if num not in cache:
                    cache[num] = await xk.get_comic(num)  # None => no such comic
                comic = cache[num]
                if comic is not None:
                    # A pushed comic moves the /prev and /next position only if the
                    # user is up to date. Someone browsing old comics keeps their place.
                    at_head = rec.get("cursor") in (None, rec["last_sent"])
                    await send_comic(bot, uid, comic)
                    if at_head:
                        rec["cursor"] = num
                    log.info("sent #%s to %s", num, uid)
                rec["last_sent"] = num
                store.save()
        except Forbidden:
            rec["active"] = False
            store.save()
            await notify_admin(
                bot,
                f"🚫 {user_label(uid, rec)} has blocked the bot, so I've stopped sending to them. "
                "Deliveries resume if they message the bot again.",
            )
        except Exception as e:
            log.exception("delivery to %s failed", uid)
            errors.append(f"delivery to {uid}: {e!r}")
    return errors


async def check_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        errors = await run_check(ctx.bot)
    except Exception as e:  # shouldn't happen, but never let the job die silently
        log.exception("check crashed")
        errors = [f"check crashed: {e!r}"]

    if errors:
        health.consecutive_failures += 1
        health.last_error = errors[0]
        log.warning("check failed (%s in a row)", health.consecutive_failures)
        if health.consecutive_failures >= ALERT_AFTER_FAILURES and not health.alerted:
            health.alerted = True
            await notify_admin(
                ctx.bot,
                f"⚠️ <b>xkcd bot is having trouble</b>\n{health.consecutive_failures} checks in a row have failed.\n"
                f"First error: <code>{esc(redact(errors[0])[:500])}</code>",
            )
    else:
        health.last_ok = datetime.now(timezone.utc)
        if health.alerted:
            await notify_admin(ctx.bot, "✅ xkcd bot has recovered.")
        health.consecutive_failures = 0
        health.alerted = False
        health.last_error = None
    touch_heartbeat()


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    err = ctx.error
    if isinstance(err, Conflict):
        log.error("Another instance is polling with this bot token! Stop the other one.")
        return
    if isinstance(err, NetworkError) and not isinstance(err, BadRequest):
        log.warning("network error talking to Telegram: %s", redact(str(err)))
        return
    log.error("unhandled error", exc_info=err)
    # Tell the admin, but at most once an hour.
    if time.monotonic() - health.last_error_alert > 3600:
        health.last_error_alert = time.monotonic()
        await notify_admin(
            ctx.bot,
            f"⚠️ <b>xkcd bot hit an unexpected error</b>\n<code>{esc(redact(repr(err))[:500])}</code>",
        )


# ------------------------------------------------------------------- setup ----


async def post_init(app: App) -> None:
    store.ensure_admin(ADMIN_ID)
    common = [
        BotCommand("latest", "The newest comic"),
        BotCommand("random", "A random comic"),
        BotCommand("xkcd", "A specific comic, e.g. /xkcd 927"),
        BotCommand("prev", "The comic before the last one you saw"),
        BotCommand("next", "The comic after the last one you saw"),
        BotCommand("pause", "Stop new-comic notifications"),
        BotCommand("resume", "Turn notifications back on"),
        BotCommand("help", "Show commands"),
    ]
    admin = common + [
        BotCommand("users", "Manage who has access"),
        BotCommand("status", "Bot health"),
    ]
    try:
        await app.bot.set_my_commands(common)
        await app.bot.set_my_commands(admin, scope=BotCommandScopeChat(ADMIN_ID))
    except Exception:
        log.exception("couldn't set command menu (non-fatal)")
    log.info("started as @%s, admin %s, checking every %ss", app.bot.username, ADMIN_ID, CHECK_INTERVAL)


async def post_shutdown(app: App) -> None:
    await xk.close()


def build_app() -> App:
    global store, xk
    store = Store(STATE_FILE)
    xk = XkcdClient(MAIN_SITE_ONLY)

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .defaults(
            Defaults(
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        )
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(TypeHandler(Update, gate), group=-1)
    app.add_handler(CommandHandler(["start", "help"], cmd_help))
    app.add_handler(CommandHandler("latest", cmd_latest))
    app.add_handler(CommandHandler("random", cmd_random))
    app.add_handler(CommandHandler("xkcd", cmd_xkcd))
    app.add_handler(CommandHandler("prev", cmd_prev))
    app.add_handler(CommandHandler("next", cmd_next))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(?:(?:a|r):\d+|(?:ua|ur):\d+:\d+|up:\d+)$"))
    app.add_error_handler(on_error)

    job_queue = app.job_queue
    assert job_queue is not None, "needs python-telegram-bot[job-queue]"
    job_queue.run_repeating(check_job, interval=CHECK_INTERVAL, first=5, name="check")
    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    # httpx logs every request URL at INFO, and Telegram's URLs contain the bot token.
    for noisy in ("httpx", "httpcore", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if not BOT_TOKEN or not ADMIN_ID:
        sys.exit("BOT_TOKEN and ADMIN_CHAT_ID environment variables are required")

    build_app().run_polling(allowed_updates=["message", "callback_query"])
    log.info("bye")


if __name__ == "__main__":
    main()
