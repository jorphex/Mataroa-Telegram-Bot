import logging
from contextlib import suppress
from typing import Any, Dict, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes, ConversationHandler

from constants import (
    CB_CANCEL,
    CB_CONFIRM_DELETE,
    CB_DELETE_PREFIX,
    CB_UNDO_DELETE_PREFIX,
    CONFIRM_DELETE,
    DELETE_GRACE_SEC,
    ENTER_DELETE_SLUG,
    K_POSTS_CACHE,
    MESSAGES,
)
from handler_state import (
    gate_callback,
    record_retry_action,
    resolve_token_to_slug,
    token_for_slug,
)
from handler_ui import cancel_keyboard, retry_keyboard
from handler_utils import (
    api_call,
    ensure_allowed,
    ensure_api_key_or_prompt,
    ensure_private,
    http_2xx,
    is_valid_slug,
    save_users_data,
    send_or_edit,
    with_status,
)
from storage import users_data

logger = logging.getLogger(__name__)

def _pending_deletes(context: ContextTypes.DEFAULT_TYPE) -> Dict[str, Any]:
    return context.user_data.setdefault("pending_deletes", {})


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return ConversationHandler.END
    if context.args:
        slug_arg = context.args[0]
        if not is_valid_slug(slug_arg):
            await update.message.reply_text(MESSAGES["PROMPT_VALID_SLUG"])
            return ENTER_DELETE_SLUG
        return await _begin_delete(update, context, slug_arg)
    await update.message.reply_text(
        "✏️ Enter the slug of the post you want to delete:", reply_markup=cancel_keyboard()
    )
    return ENTER_DELETE_SLUG


async def inline_delete_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    if not await gate_callback(query, context):
        return ConversationHandler.END
    # Ensure API key configured
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return ConversationHandler.END
    tok = query.data.split(CB_DELETE_PREFIX, 1)[1]
    slug = resolve_token_to_slug(context, tok)
    if not slug or not is_valid_slug(slug):
        await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
        return ConversationHandler.END
    return await _begin_delete(update, context, slug)


async def enter_delete_slug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_DELETE_SLUG
    slug = update.message.text.strip()
    if not slug or not is_valid_slug(slug):
        await update.message.reply_text(MESSAGES["PROMPT_VALID_SLUG"], reply_markup=cancel_keyboard())
        return ENTER_DELETE_SLUG
    return await _begin_delete(update, context, slug)


async def _begin_delete(update: Update, context: ContextTypes.DEFAULT_TYPE, slug: str):
    user = users_data[update.effective_user.id]
    if not user.settings.get("confirm_before_delete", True):
        await schedule_delete_with_undo(update, context, slug)
        return ConversationHandler.END

    token = token_for_slug(context, slug)
    keyboard = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(
                MESSAGES["BUTTON_YES_DELETE"], callback_data=f"{CB_CONFIRM_DELETE}:{token}"
            ),
            InlineKeyboardButton(MESSAGES["BUTTON_CANCEL"], callback_data=CB_CANCEL),
        ]]
    )
    await send_or_edit(update, MESSAGES["CONFIRM_DELETE"].format(slug=slug), reply_markup=keyboard)
    return CONFIRM_DELETE


async def schedule_delete_with_undo(
    update: Update, context: ContextTypes.DEFAULT_TYPE, slug: str
) -> None:
    user_id = update.effective_user.id
    user = users_data[user_id]
    api_key = user.api_key

    token = token_for_slug(context, slug)
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton(
            MESSAGES["BUTTON_UNDO_DELETE"], callback_data=f"{CB_UNDO_DELETE_PREFIX}{token}"
        )]]
    )
    text = MESSAGES["DELETING_IN"].format(slug=slug, seconds=DELETE_GRACE_SEC)
    pending = _pending_deletes(context)
    existing = pending.pop(slug, None)
    if existing:
        with suppress(Exception):
            existing.schedule_removal()

    query = update.callback_query
    # Start the grace period only after Telegram accepts the Undo keyboard.
    if query:
        await query.edit_message_text(text, reply_markup=keyboard)
        message = query.message
    else:
        message = await update.message.reply_text(text, reply_markup=keyboard)

    chat_id = message.chat_id if message is not None else None
    message_id = message.message_id if message is not None else None
    try:
        action = await record_retry_action(user, "delete", slug=slug)
    except Exception:
        await notify_delete_result(
            context, chat_id, message_id, MESSAGES["FAILED_DELETE_POST_FMT"].format(slug=slug)
        )
        raise

    pending[slug] = context.job_queue.run_once(
        execute_delete_job,
        DELETE_GRACE_SEC,
        user_id=user_id,
        data={
            "api_key": api_key,
            "slug": slug,
            "chat_id": chat_id,
            "message_id": message_id,
            "retry_id": action["retry_id"],
        },
    )


async def notify_delete_result(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: Optional[int],
    message_id: Optional[int],
    text: str,
    *,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    if chat_id is None:
        return
    if message_id is not None:
        try:
            await context.application.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup,
            )
            return
        except Exception:
            pass
    with suppress(Exception):
        await context.application.bot.send_message(
            chat_id, text=text, reply_markup=reply_markup
        )


async def execute_delete_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Execute the actual delete call after the grace period and edit the pending message."""
    job = context.job
    data = job.data
    user_id = job.user_id
    slug = data["slug"]
    chat_id = data["chat_id"]
    message_id = data["message_id"]

    pending = _pending_deletes(context)
    if pending.get(slug) is not job:
        return
    del pending[slug]

    try:
        response, _ = await api_call("DELETE", data["api_key"], slug=slug)
    except Exception:
        logger.exception("Delete job failed")
        response = None

    user = users_data.get(user_id)
    action = user.last_action if user is not None else {}
    owns_retry = action.get("retry_id") == data["retry_id"]
    if http_2xx(response):
        context.user_data.pop(K_POSTS_CACHE, None)
        if owns_retry:
            user.last_action = {}
            try:
                await save_users_data()
            except Exception:
                logger.exception("Failed to clear retry state after deletion")
        await notify_delete_result(
            context,
            chat_id,
            message_id,
            MESSAGES["POST_DELETED"].format(slug=slug),
        )
        return

    await notify_delete_result(
        context,
        chat_id,
        message_id,
        with_status(MESSAGES["FAILED_DELETE_POST_FMT"].format(slug=slug), response),
        reply_markup=retry_keyboard(action) if owns_retry else None,
    )


async def undo_delete_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle Undo action for a scheduled deletion if still pending."""
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    if not await gate_callback(query, context):
        return ConversationHandler.END
    tok = query.data.split(":", 1)[1]
    slug = resolve_token_to_slug(context, tok)
    if not slug:
        try:
            await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
        except Exception:
            pass
        return ConversationHandler.END
    job = _pending_deletes(context).pop(slug, None)
    if job is None:
        text = MESSAGES["TOO_LATE_UNDO"]
    else:
        with suppress(Exception):
            job.schedule_removal()
        text = MESSAGES["UNDO_DELETE_CANCELLED"].format(slug=slug)
    with suppress(Exception):
        await query.edit_message_text(text)


async def confirm_delete_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    if not await gate_callback(query, context):
        return CONFIRM_DELETE
    if not query.data.startswith(CB_CONFIRM_DELETE):
        await query.answer(MESSAGES["INVALID_OR_STALE_ACTION"])  # best effort
        return CONFIRM_DELETE
    tok = query.data.split(":", 1)[1] if ":" in query.data else ""
    slug = resolve_token_to_slug(context, tok) if tok else None
    if not slug or not is_valid_slug(slug):
        await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
        return ConversationHandler.END
    await schedule_delete_with_undo(update, context, slug)
    return ConversationHandler.END
