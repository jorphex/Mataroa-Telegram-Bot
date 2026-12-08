import logging
import time
from contextlib import suppress

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from constants import (
    ALLOWED_PREVIEW_LENGTHS,
    CB_SETTINGS_CONFIRM,
    CB_SETTINGS_FORMAT,
    CB_SETTINGS_MODE,
    CB_SETTINGS_PREV_PREFIX,
    DEFAULT_PREVIEW_LENGTH,
    LIST_COOLDOWN_SEC,
    MESSAGES,
)
from handler_delete import DeleteTarget, schedule_delete_with_undo
from handler_lists import apply_publish_toggle
from handler_posts import _submit_create_post, _submit_update_post
from handler_state import gate_callback, retry_callback_data
from handler_utils import (
    api_call,
    cooldown_ok,
    ensure_allowed,
    ensure_api_key_or_prompt,
    ensure_private,
    http_2xx,
    is_valid_slug,
    safe_chat_id,
    schedule_users_data_save,
    with_status,
)
from storage import users_data

logger = logging.getLogger(__name__)

def build_settings_text(user_id: int) -> str:
    u = users_data[user_id]
    return (
        f"{MESSAGES['SETTINGS_HEADER']}\n"
        f"- Default publish mode: {u.settings.get('default_publish_mode', 'draft')}\n"
        f"- Preview length: {u.settings.get('preview_length', DEFAULT_PREVIEW_LENGTH)}\n"
        f"- Preview format: {u.settings.get('preview_format', 'markdown')}\n"
        f"- Confirm before delete: {u.settings.get('confirm_before_delete', True)}\n"
    )


def build_settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(MESSAGES["BUTTON_TOGGLE_DEFAULT_MODE"], callback_data=CB_SETTINGS_MODE)],
            [
                InlineKeyboardButton("Preview 140", callback_data=f"{CB_SETTINGS_PREV_PREFIX}140"),
                InlineKeyboardButton("280", callback_data=f"{CB_SETTINGS_PREV_PREFIX}280"),
                InlineKeyboardButton("500", callback_data=f"{CB_SETTINGS_PREV_PREFIX}500"),
            ],
            [InlineKeyboardButton(MESSAGES["BUTTON_TOGGLE_PREVIEW_FORMAT"], callback_data=CB_SETTINGS_FORMAT)],
            [InlineKeyboardButton(MESSAGES["BUTTON_TOGGLE_CONFIRM_DELETE"], callback_data=CB_SETTINGS_CONFIRM)],
        ]
    )


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return
    if not await ensure_private(update, context):
        return
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return
    await update.message.reply_text(build_settings_text(user_id), reply_markup=build_settings_keyboard())


async def settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return
    if not await ensure_private(update, context):
        return
    if not await gate_callback(query, context):
        return
    # Ensure API key configured
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return
    u = users_data[user_id]
    parts = query.data.split(":")
    if len(parts) >= 2 and parts[1] == "mode":
        u.settings["default_publish_mode"] = (
            "publish" if u.settings.get("default_publish_mode") == "draft" else "draft"
        )
    elif len(parts) >= 2 and parts[1] == "format":
        u.settings["preview_format"] = (
            "plain" if u.settings.get("preview_format", "markdown") == "markdown" else "markdown"
        )
    elif len(parts) >= 3 and parts[1] == "prev":
        try:
            val = int(parts[2])
            if val in ALLOWED_PREVIEW_LENGTHS:
                u.settings["preview_length"] = val
        except Exception:
            pass
    elif len(parts) >= 2 and parts[1] == "confirm":
        u.settings["confirm_before_delete"] = not u.settings.get(
            "confirm_before_delete", True
        )
    await schedule_users_data_save(context)
    # Re-render
    try:
        await query.edit_message_text(build_settings_text(user_id), reply_markup=build_settings_keyboard())
    except Exception:
        pass


# ----- Status -----
async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return
    if not await ensure_private(update, context):
        return
    if not cooldown_ok(context, key="status", threshold=LIST_COOLDOWN_SEC):
        await update.message.reply_text(MESSAGES["PLEASE_WAIT"])
        return
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return
    api_key = users_data[user_id].api_key
    start = time.monotonic()
    response, _ = await api_call(
        "GET", api_key, parse_json=False, context=context, chat_id=safe_chat_id(update)
    )
    elapsed_ms = int((time.monotonic() - start) * 1000)
    if http_2xx(response):
        await update.message.reply_text(MESSAGES["STATUS_API_REACHABLE"].format(ms=elapsed_ms))
    else:
        await update.message.reply_text(with_status(MESSAGES["STATUS_API_UNREACHABLE"], response))


def _post_retry_payload(payload: dict, current_slug: str | None) -> dict | None:
    title, body, published_at = payload.get("title"), payload.get("body"), payload.get("published_at")
    if not isinstance(title, str) or not isinstance(body, str):
        return None
    if published_at is not None and not isinstance(published_at, str):
        return None

    post = {"title": title, "body": body, "published_at": published_at}
    proposed_slug = payload.get("slug")
    if (
        current_slug
        and isinstance(proposed_slug, str)
        and proposed_slug != current_slug
        and is_valid_slug(proposed_slug)
    ):
        post["slug"] = proposed_slug
    return post


# ----- Retry Handler -----
async def retry_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return
    if not await ensure_private(update, context):
        return
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return
    last = users_data[user_id].last_action
    action = last.get("type")
    retry_id = last.get("retry_id")
    if (
        not isinstance(action, str)
        or not isinstance(retry_id, str)
        or not retry_id
        or query.data != retry_callback_data(action, retry_id)
    ):
        # A replay may reference a message that now contains a live Undo button.
        message_key = "INVALID_OR_STALE_ACTION" if last else "NO_ACTION_TO_RETRY"
        with suppress(TelegramError):
            await query.answer(MESSAGES[message_key], show_alert=True)
        return
    if not await gate_callback(query, context):
        return
    payload = last.get("payload")
    if action in ("create", "update", "togglepub") and not isinstance(payload, dict):
        await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
        return
    slug = last.get("slug")
    if action in ("update", "togglepub", "delete"):
        if not isinstance(slug, str) or not is_valid_slug(slug):
            await query.edit_message_text(MESSAGES["INVALID_SLUG"])
            return
    if action in ("create", "update"):
        payload = _post_retry_payload(payload, slug if action == "update" else None)
        if payload is None:
            await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
            return
    if action == "togglepub":
        if "published_at" not in payload or (
            payload["published_at"] is not None and not isinstance(payload["published_at"], str)
        ):
            await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
            return

    outcome_messages = {
        "update": "UPDATE_OUTCOME_UNKNOWN",
        "togglepub": "PUBLISH_OUTCOME_UNKNOWN",
        "delete": "DELETE_OUTCOME_UNKNOWN",
    }
    fingerprint = last.get("fingerprint")
    if action in outcome_messages:
        if last.get("rejected") is not True:
            await query.edit_message_text(MESSAGES[outcome_messages[action]].format(slug=slug))
            return
        if not isinstance(fingerprint, str) or len(fingerprint) != 64:
            await query.edit_message_text(MESSAGES["POST_ACTION_STALE"])
            return

    if action == "create":
        if last.get("rejected") is not True:
            await query.edit_message_text(MESSAGES["CREATE_OUTCOME_UNKNOWN"])
            return
        await _submit_create_post(query, context, payload)
    elif action == "update":
        await _submit_update_post(query, context, slug, payload, fingerprint=fingerprint)
    elif action == "togglepub":
        await apply_publish_toggle(query, context, slug, payload, fingerprint=fingerprint)
    elif action == "delete":
        target = DeleteTarget(users_data[user_id].api_key, slug, fingerprint)
        await schedule_delete_with_undo(update, context, target, retry_action=last)
    else:
        await query.edit_message_text(MESSAGES["UNSUPPORTED_RETRY"])


# ----- Global Error Handler -----
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    try:
        uid = None
        if isinstance(update, Update) and update.effective_user:
            uid = update.effective_user.id
        logger.error("Error for user %s: %s", uid, getattr(context, "error", None))
    except Exception:
        logger.error("Unhandled error: %s", getattr(context, "error", None))
