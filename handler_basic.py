from contextlib import suppress
from dataclasses import replace

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes, ConversationHandler

from constants import (
    ENTER_API_KEY,
    K_API_KEY_PROMPT_ID,
    K_POST_TOKENS,
    K_POST_TOKENS_BY_SLUG,
    MESSAGES,
)
from handler_state import (
    begin_workflow,
    end_workflow,
    invalidate_posts_cache,
    retry_state_lock,
)
from handler_ui import cancel_keyboard
from handler_utils import ensure_allowed, ensure_private, send_or_edit
from storage import UserData, save_users_data, users_data


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat and chat.type != "private":
        await update.message.reply_text(MESSAGES["SET_API_PRIVATE"])
        return None
    if not await ensure_allowed(update, context):
        return None
    begin_workflow(context)
    prompt = await update.message.reply_text(
        MESSAGES["START_WELCOME"],
        reply_markup=cancel_keyboard(context),
    )
    context.user_data[K_API_KEY_PROMPT_ID] = prompt.message_id
    return ENTER_API_KEY


async def enter_api_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat and chat.type != "private":
        await update.message.reply_text(MESSAGES["SET_API_PRIVATE"])
        return ConversationHandler.END
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    user_id = update.message.from_user.id
    api_key = update.message.text.strip()
    async with retry_state_lock(context):
        previous = users_data.get(user_id)
        if previous is None or previous.api_key != api_key:
            updated = (
                UserData(api_key=api_key)
                if previous is None
                else replace(previous, api_key=api_key, last_action={})
            )
            await save_users_data(updated_user=(user_id, updated))
            invalidate_posts_cache(context)
            for key in (K_POST_TOKENS, K_POST_TOKENS_BY_SLUG):
                context.user_data.pop(key, None)
    end_workflow(context)
    with suppress(TelegramError):
        await update.message.reply_text(MESSAGES["API_SAVED"])
    return ConversationHandler.END


# /help: Show help information
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return
    await send_or_edit(update, MESSAGES["HELP_TEXT"])


# Global cancel handler (for messages & inline keyboards)
async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return None
    query = update.callback_query
    setup_prompt_id = context.user_data.get(K_API_KEY_PROMPT_ID)
    end_workflow(context)
    if query:
        try:
            await query.answer()
        except Exception:
            pass
        message_key = "OP_CANCELLED"
        if query.message and query.message.message_id == setup_prompt_id:
            message_key = "API_KEY_SETUP_CANCELLED"
        await send_or_edit(update, MESSAGES[message_key])
    else:
        with suppress(TelegramError):
            await update.message.reply_text(MESSAGES["OP_CANCELLED"])
    return ConversationHandler.END
