"""Everything xkcd-specific: fetching comics, vetting images, and sending one
comic to a Telegram chat as one or two messages.

Link-preview suppression and HTML parse mode come from the Application's
`Defaults` (see bot.py), so they apply to every message sent here.
"""

import asyncio
import html
import io
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx
from PIL import Image as PILImage
from telegram import Bot, InputFile
from telegram.error import BadRequest, NetworkError, RetryAfter

log = logging.getLogger("xkcd-bot.xkcd")

# Telegram's limits for sendPhoto.
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_PHOTO_DIMENSION_SUM = 10_000  # width + height
MAX_PHOTO_RATIO = 20  # longer side / shorter side
# Telegram scales photos down to roughly this on the longer side. Images that
# would shrink below MIN_PHOTO_SCALE are illegible, so they're sent as files.
PHOTO_RESIZE_SIDE = 1280
MIN_PHOTO_SCALE = 0.6
# Bot upload limit for documents and animations.
MAX_FILE_BYTES = 50 * 1024 * 1024
# Telegram's cap on photo/animation/document captions, counted in UTF-16 code
# units after formatting is parsed (so HTML tags don't count).
CAPTION_LIMIT = 1024

ALERT = "🚨"  # flags the "see main site" link so it stands out

# Comics whose title should link somewhere other than the usual page.
TITLE_URL_OVERRIDES = {880: "https://3d.xkcd.com/"}


@dataclass
class Image:
    kind: str  # "photo", "animation" or "document"
    filename: str
    data: bytes


@dataclass
class Comic:
    num: int
    title: str
    alt: str
    image: Image | None  # None => post fallback_text (or "see main site") instead
    fallback_text: str | None = None  # HTML-safe text to post in place of the image
    published: date | None = None

    @property
    def page_url(self) -> str:
        return f"https://xkcd.com/{self.num}/"

    @property
    def title_url(self) -> str:
        return TITLE_URL_OVERRIDES.get(self.num, self.page_url)

    @property
    def explain_url(self) -> str:
        return f"https://www.explainxkcd.com/wiki/index.php/{self.num}"


# #404 is the joke comic: xkcd.com/404 is the server's "not found" page, so there's
# no JSON for it. explain xkcd lists it as "404: Not Found", released 2008-04-01,
# with no title text, so the alt text below is our own invention.
NOT_FOUND_NUM = 404
NOT_FOUND_COMIC = Comic(
    num=NOT_FOUND_NUM,
    title="Not Found",
    alt="This message intentionally left blank.",
    image=None,
    fallback_text="This comic not found.",
    published=date(2008, 4, 1),
)


# ----------------------------------------------------------------- fetching ----


class XkcdClient:
    def __init__(self, main_site_only: Iterable[int] = ()) -> None:
        self.main_site_only = set(main_site_only)
        self.http = httpx.AsyncClient(
            headers={"User-Agent": "xkcd-telegram-bot (personal use)"},
            timeout=60,
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self.http.aclose()

    async def _fetch_json(self, num: int | None) -> dict[str, Any] | None:
        url = "https://xkcd.com/info.0.json" if num is None else f"https://xkcd.com/{num}/info.0.json"
        r = await self.http.get(url)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        data: dict[str, Any] = r.json()
        return data

    async def latest_num(self) -> int:
        data = await self._fetch_json(None)
        if data is None:
            raise RuntimeError("xkcd returned 404 for the latest comic")
        return int(data["num"])

    async def get_comic(self, num: int | None = None) -> Comic | None:
        """Fetch a comic (latest if num is None). Returns None if it doesn't exist
        (e.g. a number past the latest). Network errors propagate. #404 is
        synthesized, see NOT_FOUND_COMIC."""
        if num == NOT_FOUND_NUM:
            return NOT_FOUND_COMIC
        data = await self._fetch_json(num)
        if data is None:
            return None
        image = await self._prepare_image(data)
        return Comic(
            num=data["num"],
            title=data["title"],
            alt=data.get("alt", ""),
            image=image,
            published=_parse_date(data),
        )

    async def _prepare_image(self, data: dict[str, Any]) -> Image | None:
        """Download and vet the image. None => use "see main site" instead."""
        num = data["num"]
        img_url = data.get("img", "")
        ext = img_url.rsplit(".", 1)[-1].lower()

        if num in self.main_site_only:
            log.info("#%s: listed in MAIN_SITE_ONLY, using main site", num)
            return None
        # Interactive/special comics tend to carry extra_parts or a non-image img.
        # social_preview is only a crop for link previews and says nothing about
        # the comic itself, so ignore it: img is judged by our own rules.
        extra = set(data.get("extra_parts", {})) - {"social_preview"}
        if extra:
            log.info("#%s: has extra_parts %s, using main site", num, sorted(extra))
            return None
        if ext not in {"png", "jpg", "jpeg", "gif"}:
            log.info("#%s: img is not a supported image (%r), using main site", num, img_url)
            return None

        r = await self.http.get(img_url)
        r.raise_for_status()
        # Pillow work is CPU-bound; keep it off the event loop.
        return await asyncio.to_thread(_vet_image, num, r.content, ext)


def _parse_date(data: dict[str, Any]) -> date | None:
    """xkcd gives year/month/day as unpadded strings, e.g. "2026", "1", "5"."""
    try:
        return date(int(data["year"]), int(data["month"]), int(data["day"]))
    except (KeyError, TypeError, ValueError):
        return None


def _vet_image(num: int, raw: bytes, ext: str) -> Image | None:
    try:
        im = PILImage.open(io.BytesIO(raw))
        w, h = im.size
    except Exception as e:  # undecodable, decompression bomb, ...
        log.info("#%s: can't decode image (%s), using main site", num, e)
        return None

    if len(raw) > MAX_FILE_BYTES:
        log.info("#%s: image too big to upload (%s bytes)", num, len(raw))
        return None

    if im.format == "GIF" and getattr(im, "is_animated", False):
        return Image("animation", "comic.gif", raw)

    # Transparent images render with a black background in Telegram's dark
    # theme, so flatten them onto white.
    has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
    if has_alpha:
        rgba = im.convert("RGBA")
        bg = PILImage.new("RGBA", rgba.size, "white")
        bg.alpha_composite(rgba)
        out = io.BytesIO()
        bg.convert("RGB").save(out, "PNG")
        raw = out.getvalue()
        ext = "png"
        if len(raw) > MAX_FILE_BYTES:
            return None

    as_file = (
        len(raw) > MAX_PHOTO_BYTES
        or w + h > MAX_PHOTO_DIMENSION_SUM
        or max(w, h) / max(1, min(w, h)) > MAX_PHOTO_RATIO
        or PHOTO_RESIZE_SIDE / max(w, h) < MIN_PHOTO_SCALE
    )
    if as_file:
        log.info("#%s: sending as file (%sx%s, %s bytes)", num, w, h, len(raw))
        return Image("document", f"xkcd-{num}.{ext}", raw)

    return Image("photo", f"comic.{ext}", raw)


# ----------------------------------------------------------------- sending ----


def _visible_len(html_text: str) -> int:
    """Length as Telegram counts it: tags don't count, entities are decoded."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", html_text))
    return len(plain.encode("utf-16-le")) // 2


def _seconds(retry_after: float | timedelta) -> float:
    return retry_after.total_seconds() if isinstance(retry_after, timedelta) else retry_after


async def with_retry[T](fn: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
    """Call a Telegram send method, riding out rate limits and network blips.
    Permanent errors (Forbidden, BadRequest, ...) propagate immediately."""
    for attempt in range(5):
        try:
            return await fn(*args, **kwargs)
        except RetryAfter as e:
            wait = _seconds(e.retry_after) + 1
            log.warning("rate limited, waiting %ss", wait)
            await asyncio.sleep(wait)
        except BadRequest:
            raise  # a NetworkError subclass, but retrying won't help
        except NetworkError as e:
            if attempt == 4:
                raise
            log.warning("network error (%s), retrying", e)
            await asyncio.sleep(2**attempt)
    raise RuntimeError("gave up after repeated rate limiting")


async def _send_image(bot: Bot, chat_id: int, img: Image, caption: str | None) -> None:
    file = InputFile(img.data, filename=img.filename)
    if img.kind == "animation":
        await with_retry(bot.send_animation, chat_id, animation=file, caption=caption, read_timeout=60, write_timeout=60)
    elif img.kind == "document":
        await with_retry(
            bot.send_document,
            chat_id,
            document=file,
            caption=caption,
            disable_content_type_detection=True,  # keep it a plain file
            read_timeout=60,
            write_timeout=60,
        )
    else:
        await with_retry(bot.send_photo, chat_id, photo=file, caption=caption, read_timeout=60, write_timeout=60)


async def send_comic(bot: Bot, chat_id: int, comic: Comic) -> None:
    """Send one comic. The text always starts with the date, number and title,
    because the last message sent is what the chat list previews.

    - Image: one message, the image with all the text as its caption. Oversized
      images are sent as a file rather than a photo.
    - Image, but the text is too long for a caption: the image alone, followed
      by a second message with all the text.
    - No usable image: one text message with a link in the image's place.
    """
    number_title = f'#{comic.num}: <a href="{comic.title_url}">{html.escape(comic.title)}</a>'
    header = f"{comic.published.isoformat()} {number_title}" if comic.published else number_title
    alt = f"<tg-spoiler>{html.escape(comic.alt)}</tg-spoiler>"
    explain = f'<a href="{comic.explain_url}">explain xkcd</a>'
    text = f"{header}\n{alt}\n{explain}"

    if comic.image:
        fits = _visible_len(text) <= CAPTION_LIMIT
        try:
            await _send_image(bot, chat_id, comic.image, text if fits else None)
        except BadRequest as e:
            log.warning("#%s: Telegram rejected image (%s), using main site", comic.num, e)
        else:
            if not fits:
                await with_retry(bot.send_message, chat_id, text)
            return

    image_link = comic.fallback_text or f'{ALERT} <a href="{comic.page_url}">See main site</a> {ALERT}'
    await with_retry(bot.send_message, chat_id, f"{header}\n{image_link}\n{alt}\n{explain}")
