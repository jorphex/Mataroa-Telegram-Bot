import asyncio
import logging
import os
import re
import time
from datetime import datetime
from functools import lru_cache
from json import JSONDecodeError
from typing import Any, Optional, Set, Tuple
from urllib.parse import urlparse

import httpx
from telegram import InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes
from telegram.helpers import escape_markdown

from constants import (
    ALLOWED_PREVIEW_FORMATS,
    ALLOWED_PREVIEW_LENGTHS,
    API_MAX_RETRIES,
    API_RETRY_BACKOFF,
    API_URL,
    DEFAULT_PREVIEW_LENGTH,
    DRAFT_COOLDOWN_SEC,
    HTTP_TIMEOUT,
    K_SAVE_JOB,
    MESSAGES,
    SAVE_DEBOUNCE_SEC,
    SLUG_RE,
)
from storage import save_users_data, users_data

logger = logging.getLogger(__name__)
_http_client: Optional[httpx.AsyncClient] = None

def get_user_id(update: Update) -> Optional[int]:
    """Return the effective user id from update if available."""
    if update.effective_user:
        return update.effective_user.id
    return None


def extract_message_text(message: Any) -> str:
    """Return message text with formatting preserved when possible."""
    if message is None:
        return ""
    text = getattr(message, "text", None)
    if not isinstance(text, str) or not text:
        return ""
    entities = getattr(message, "entities", None)
    if entities:
        for attr in ("text_markdown", "text_markdown_v2"):
            try:
                val = getattr(message, attr, None)
            except Exception:
                continue
            if isinstance(val, str) and val:
                return val
    return text


def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient()
    return _http_client


async def close_http_client(_: Optional[Any] = None) -> None:
    global _http_client
    if _http_client is not None:
        try:
            await _http_client.aclose()
        except Exception:
            pass
        _http_client = None


async def _run_save_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        context.application.bot_data.pop(K_SAVE_JOB, None)
    except Exception:
        pass
    await save_users_data()


async def schedule_users_data_save(
    context: ContextTypes.DEFAULT_TYPE, delay: float = SAVE_DEBOUNCE_SEC
) -> None:
    try:
        job_queue = context.job_queue
        bot_data = context.application.bot_data
    except Exception:
        await save_users_data()
        return
    job = bot_data.get(K_SAVE_JOB)
    if job and getattr(job, "enabled", True):
        return
    try:
        bot_data[K_SAVE_JOB] = job_queue.run_once(_run_save_job, delay)
    except Exception:
        await save_users_data()


@lru_cache(maxsize=1)
def allowed_user_ids() -> Optional[Set[int]]:
    raw_allowed = os.getenv("MATAROA_BOT_ALLOWED_USERS", "").strip()
    if not raw_allowed:
        return None
    allowed: Set[int] = set()
    for part in raw_allowed.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            allowed.add(int(part))
        except ValueError:
            logger.warning("Ignoring invalid MATAROA_BOT_ALLOWED_USERS entry: %s", part)
    return allowed


async def ensure_allowed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed = allowed_user_ids()
    if allowed is None:
        return True
    user_id = get_user_id(update)
    if user_id in allowed:
        return True
    if update.callback_query:
        try:
            await update.callback_query.answer(MESSAGES["ACCESS_DENIED"], show_alert=True)
        except Exception:
            pass
    elif update.message:
        await update.message.reply_text(MESSAGES["ACCESS_DENIED"])
    return False


def slugify(title: str) -> str:
    s = title.strip().lower()
    s = re.sub(r"[^a-z0-9\s-]", "", s)
    s = re.sub(r"[\s_-]+", "-", s)
    s = re.sub(r"^-+|-+$", "", s)
    return s


def is_valid_slug(slug: str) -> bool:
    return bool(SLUG_RE.match(slug))


def truncate(text: str, length: int) -> str:
    if length <= 0:
        return ""
    if len(text) <= length:
        return text
    return text[:length - 1] + "…"


def now_date_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def cooldown_ok(
    context: ContextTypes.DEFAULT_TYPE, key: str = "tap", threshold: float = DRAFT_COOLDOWN_SEC
) -> bool:
    """Return True if monotonic cooldown window has elapsed for the provided key."""
    now = time.monotonic()
    last = context.user_data.get(f"last_{key}", 0.0)
    if now - last < threshold:
        return False
    context.user_data[f"last_{key}"] = now
    return True


async def send_typing(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    """Send a typing indicator; ignore failures."""
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except Exception:
        pass


def is_valid_absolute_url(url: str) -> bool:
    try:
        u = urlparse(url)
        return u.scheme in ("http", "https") and bool(u.netloc)
    except Exception:
        return False


def mdv2(s: str) -> str:
    return escape_markdown(s or "", version=2)


def safe_truncate_md(s: str, max_len: int) -> str:
    """Truncate a MarkdownV2 string to max_len, avoiding dangling escape backslashes."""
    if max_len <= 0:
        return ""
    if max_len == 1:
        return "…"
    if len(s) <= max_len:
        return s
    cut = max_len - 1
    while cut > 0 and s[cut - 1] == "\\":
        cut -= 1
    return s[:cut] + "…"


def get_effective_preview_length(user_id: int) -> int:
    """Return user's preview length if valid else DEFAULT_PREVIEW_LENGTH."""
    user = users_data.get(user_id)
    val = user.settings.get("preview_length") if user is not None else None
    if isinstance(val, int) and val in ALLOWED_PREVIEW_LENGTHS:
        return val
    return DEFAULT_PREVIEW_LENGTH


def get_preview_format(user_id: int) -> str:
    user = users_data.get(user_id)
    val = user.settings.get("preview_format") if user is not None else None
    return val if isinstance(val, str) and val in ALLOWED_PREVIEW_FORMATS else "markdown"


async def ensure_api_key_or_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[int]:
    """Ensure the user has an API key; prompt in message or alert in callback if missing."""
    uid = get_user_id(update)
    if uid is None:
        return None
    u = users_data.get(uid)
    if not u or not (u.api_key or "").strip():
        if update.callback_query:
            try:
                await update.callback_query.answer(
                    MESSAGES["NEED_API_KEY"], show_alert=True
                )
            except Exception:
                pass
        elif update.message:
            await update.message.reply_text(MESSAGES["NEED_API_KEY"])
        return None
    return uid


def safe_chat_id(update: Optional[Update] = None, query: Optional[Any] = None) -> Optional[int]:
    """Return chat_id from Update or CallbackQuery if available."""
    if query is not None and getattr(query, "message", None) is not None:
        return query.message.chat_id
    if update is not None:
        if getattr(update, "message", None) is not None:
            return update.message.chat_id
        if getattr(update, "effective_chat", None) is not None and update.effective_chat is not None:
            return update.effective_chat.id
    return None
async def api_call(
    method: str,
    api_key: str,
    slug: Optional[str] = None,
    payload: Optional[dict] = None,
    *,
    retry: bool = True,
    context: Optional[ContextTypes.DEFAULT_TYPE] = None,
    chat_id: Optional[int] = None,
) -> Tuple[Optional[httpx.Response], Optional[dict]]:
    """Return the Mataroa response and JSON, with retries for eligible methods."""
    # This client sends create requests without an idempotency key.
    retry = retry and method.upper() != "POST"
    url = API_URL if slug is None else f"{API_URL}{slug}/"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async def _request_once() -> Tuple[Optional[httpx.Response], Optional[dict]]:
        client = get_http_client()
        response = await client.request(
            method, url, headers=headers, json=payload, timeout=HTTP_TIMEOUT
        )
        data = None
        if response is not None:
            if response.status_code == 204:
                return response, None
            ct = (response.headers.get("Content-Type", "") or "").lower()
            if response.content and "application/json" in ct:
                try:
                    data = response.json()
                except JSONDecodeError:
                    data = None
        return response, data

    if context and chat_id:
        await send_typing(context, chat_id)
    attempts = 0
    while True:
        try:
            response, data = await _request_once()
        except httpx.HTTPError as e:
            logger.error("API call error: %s", e)
            if retry and attempts < API_MAX_RETRIES:
                await asyncio.sleep(API_RETRY_BACKOFF * (2 ** attempts))
                attempts += 1
                continue
            return None, None
        if not retry:
            return response, data
        status = response.status_code if response is not None else None
        if status is not None and (status == 429 or status >= 500):
            if attempts < API_MAX_RETRIES:
                await asyncio.sleep(API_RETRY_BACKOFF * (2 ** attempts))
                attempts += 1
                continue
        return response, data


async def ensure_private(
    update: Update, context: ContextTypes.DEFAULT_TYPE, message: str = MESSAGES["PRIVACY_DM"]
) -> bool:
    chat = update.effective_chat
    if chat and chat.type == "private":
        return True
    if update.callback_query:
        try:
            await update.callback_query.answer(message, show_alert=True)
        except Exception:
            pass
    if getattr(update, "message", None):
        try:
            await update.message.reply_text(message)
        except Exception:
            pass
    return False


# ---------- HTTP/Response Helpers ----------

def http_2xx(response: Optional[httpx.Response]) -> bool:
    return bool(response is not None and 200 <= response.status_code < 300)


def definite_write_rejection(response: Optional[httpx.Response]) -> bool:
    return response is not None and 400 <= response.status_code < 500 and response.status_code not in (408, 499)


def payload_ok(data: object) -> bool:
    return isinstance(data, dict) and bool(data.get("ok"))


def post_details(response: Optional[httpx.Response], data: Any) -> Optional[dict]:
    if isinstance(data, dict) and (
        payload_ok(data) or (http_2xx(response) and ("title" in data or "body" in data or "slug" in data))
    ):
        return data
    return None


def with_status(message: str, response: Optional[httpx.Response]) -> str:
    return message if response is None else f"{message} (HTTP {response.status_code})"


# ---------- Messaging Helper ----------
def telegram_request_not_sent(error: TelegramError) -> bool:
    # PTB preserves the HTTPX error when obtaining a connection fails.
    return isinstance(error.__cause__, (httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError))


def telegram_edit_unchanged(error: Exception) -> bool:
    return isinstance(error, BadRequest) and str(error).casefold().startswith("message is not modified")


async def send_or_edit(
    update: Update,
    text: str,
    *,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    """Send a message or edit an existing callback message with consistent options."""
    if update.callback_query:
        respond = update.callback_query.edit_message_text
    elif update.message:
        respond = update.message.reply_text
    else:
        return
    try:
        await respond(text, reply_markup=reply_markup, disable_web_page_preview=True)
    except Exception:
        pass
