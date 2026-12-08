import secrets
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import CallbackQueryLimit
from telegram.error import TelegramError
from telegram.ext import ContextTypes, ConversationHandler

from constants import (
    CB_DRAFT_BACK,
    CB_DRAFT_DELETE_PREFIX,
    CB_DRAFT_OPEN_PREFIX,
    CB_DRAFT_REPLACE_PREFIX,
    ENTER_BODY,
    ENTER_PUBLISH_CHOICE,
    ENTER_TITLE,
    K_DRAFT_REPLACEMENT,
    K_TITLE,
    MAX_DRAFT_CHARS,
    MESSAGES,
    TEMPLATES,
)
from handler_state import (
    _active_draft_data,
    _clear_active_draft,
    _has_active_draft,
    _save_draft_snapshot,
    _set_active_draft,
    begin_workflow,
    end_workflow,
    gate_callback,
    get_draft_parts,
    set_draft_parts,
)
from handler_ui import (
    build_drafts_message,
    cancel_keyboard,
    drafting_keyboard,
    publish_choice_keyboard,
    render_create_preview,
)
from handler_utils import (
    ensure_allowed,
    ensure_api_key_or_prompt,
    ensure_private,
    extract_message_text,
    get_preview_format,
    schedule_users_data_save,
    truncate,
)
from storage import users_data


@dataclass(frozen=True)
class DraftReplacement:
    draft_id: str
    active_title: str
    active_parts: tuple[str, ...]
    message_id: int
    token: str = field(default_factory=lambda: secrets.token_hex(8))

    def callback_data(self) -> str:
        return f"{CB_DRAFT_REPLACE_PREFIX}{self.token}"


async def post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return None
    if not await ensure_private(update, context):
        return None
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return None

    begin_workflow(context, users_data[user_id].api_key)
    return await _resume_draft(update, context, user_id)


async def _resume_draft(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int):
    user = users_data[user_id]
    set_draft_parts(context, user.draft_parts)
    if user.draft_title:
        context.user_data[K_TITLE] = user.draft_title
        await update.message.reply_text(
            MESSAGES["RESUME_DRAFT"].format(title=user.draft_title),
            reply_markup=drafting_keyboard(context),
        )
        return ENTER_BODY

    await update.message.reply_text(MESSAGES["ENTER_TITLE_PROMPT"], reply_markup=cancel_keyboard(context))
    return ENTER_TITLE


async def new_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return None
    if not await ensure_private(update, context):
        return None
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return None

    begin_workflow(context, users_data[user_id].api_key)
    _, _, args = (update.message.text or "").partition(" ")
    title, _, body = args.partition("|")
    title, body = title.strip(), body.strip()
    if not title:
        return await _resume_draft(update, context, user_id)

    user = users_data[user_id]
    if body:
        if len(body) > MAX_DRAFT_CHARS:
            end_workflow(context)
            await update.message.reply_text(MESSAGES["DRAFT_TOO_LONG"].format(limit=MAX_DRAFT_CHARS))
            return ConversationHandler.END
        _set_active_draft(user_id, context, title, [body])
        await schedule_users_data_save(context)
        await update.message.reply_text(
            MESSAGES["CHOOSE_PUBLICATION_OPTION"],
            reply_markup=publish_choice_keyboard(context, default_mode=user.settings.get("default_publish_mode", "draft")),
        )
        return ENTER_PUBLISH_CHOICE

    context.user_data[K_TITLE] = title
    user.draft_title = title
    await schedule_users_data_save(context)
    await update.message.reply_text(MESSAGES["NOW_SEND_BODY"], reply_markup=drafting_keyboard(context))
    return ENTER_BODY


async def enter_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_TITLE
    title = extract_message_text(update.message).strip()
    if not title:
        await update.message.reply_text(MESSAGES["PROMPT_VALID_TITLE"], reply_markup=cancel_keyboard(context))
        return ENTER_TITLE
    context.user_data[K_TITLE] = title
    # Persist as draft title for resume
    u = users_data[update.message.from_user.id]
    u.draft_title = title
    await schedule_users_data_save(context)
    await update.message.reply_text(
        MESSAGES["SEND_BODY_MULTIMSG"],
        reply_markup=drafting_keyboard(context),
    )
    return ENTER_BODY


async def enter_body(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_BODY
    text = extract_message_text(update.message)
    if not text.strip():
        await update.message.reply_text(MESSAGES["PROMPT_VALID_CONTENT"], reply_markup=drafting_keyboard(context))
        return ENTER_BODY
    if not await _append_draft_part(context, update.message.from_user.id, text):
        await update.message.reply_text(
            MESSAGES["DRAFT_TOO_LONG"].format(limit=MAX_DRAFT_CHARS),
            reply_markup=drafting_keyboard(context),
        )
        return ENTER_BODY
    await update.message.reply_text(MESSAGES["ADDED_TO_DRAFT"], reply_markup=drafting_keyboard(context))
    return ENTER_BODY


async def _append_draft_part(context: ContextTypes.DEFAULT_TYPE, user_id: int, text: str) -> bool:
    parts = get_draft_parts(context)
    if sum(len(p) for p in parts) + len(text) > MAX_DRAFT_CHARS:
        return False
    parts.append(text)
    user = users_data[user_id]
    user.draft_parts = list(parts)
    await schedule_users_data_save(context)
    return True


async def draft_preview(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_BODY
    query = update.callback_query
    if query and (not await ensure_private(update, context) or not await gate_callback(query, context)):
        return ENTER_BODY

    source = query or update.message
    markdown = get_preview_format(source.from_user.id) == "markdown"
    preview = render_create_preview(
        context.user_data.get(K_TITLE, "(no title)"),
        "\n".join(get_draft_parts(context)),
        None,
        markdown=markdown,
    )
    respond = query.edit_message_text if query else update.message.reply_text
    await respond(preview, parse_mode="MarkdownV2" if markdown else None, reply_markup=drafting_keyboard(context))
    return ENTER_BODY


async def draft_clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_BODY
    query = update.callback_query
    if query and (not await ensure_private(update, context) or not await gate_callback(query, context)):
        return ENTER_BODY

    source = query or update.message
    _clear_active_draft(source.from_user.id, context)
    await schedule_users_data_save(context)
    respond = query.edit_message_text if query else update.message.reply_text
    await respond(
        f"{MESSAGES['DRAFT_CLEARED']}\n\n{MESSAGES['ENTER_TITLE_PROMPT']}",
        reply_markup=cancel_keyboard(context),
    )
    return ENTER_TITLE


async def draft_undo_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ENTER_BODY
    if not await ensure_private(update, context):
        return ENTER_BODY
    if not await gate_callback(query, context):
        return ENTER_BODY
    parts = get_draft_parts(context)
    if parts:
        parts.pop()
        u = users_data[query.from_user.id]
        u.draft_parts = list(parts)
        await schedule_users_data_save(context)
        await query.edit_message_text(MESSAGES["REMOVED_LAST_CHUNK"], reply_markup=drafting_keyboard(context))
    else:
        await query.edit_message_text(MESSAGES["NOTHING_TO_UNDO"], reply_markup=drafting_keyboard(context))
    return ENTER_BODY


async def _save_current_draft(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> Optional[str]:
    title, parts = _active_draft_data(user_id, context)
    saved_title = _save_draft_snapshot(user_id, title, parts)
    if saved_title is not None:
        await schedule_users_data_save(context)
    return saved_title

async def draft_save_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ENTER_BODY
    if not await ensure_private(update, context):
        return ENTER_BODY
    if not await gate_callback(query, context):
        return ENTER_BODY
    user_id = query.from_user.id
    title = await _save_current_draft(user_id, context)
    if not title:
        await query.edit_message_text(MESSAGES["DRAFT_EMPTY"], reply_markup=drafting_keyboard(context))
        return ENTER_BODY
    await query.edit_message_text(
        MESSAGES["DRAFT_SAVED_AS"].format(title=title), reply_markup=drafting_keyboard(context)
    )
    return ENTER_BODY


async def save_draft_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return
    if not await ensure_private(update, context):
        return
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return
    title = await _save_current_draft(user_id, context)
    if not title:
        await update.message.reply_text(MESSAGES["DRAFT_EMPTY"])
        return
    await update.message.reply_text(MESSAGES["DRAFT_SAVED_AS"].format(title=title))


async def drafts_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return
    if not await ensure_private(update, context):
        return
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return
    text, markup = build_drafts_message(users_data[user_id].drafts)
    await update.message.reply_text(text, reply_markup=markup)


async def _render_drafts_list(query: Any, drafts: dict[str, dict[str, Any]]) -> None:
    text, markup = build_drafts_message(drafts)
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except Exception:
        pass


async def drafts_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return
    if not await ensure_private(update, context):
        return
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return
    data = query.data or ""
    opening = data.startswith(CB_DRAFT_OPEN_PREFIX)
    replacing = data.startswith(CB_DRAFT_REPLACE_PREFIX)
    pending: DraftReplacement | None = context.user_data.get(K_DRAFT_REPLACEMENT)
    if opening or replacing:
        title, parts = _active_draft_data(user_id, context)
    if replacing and (
        pending is None
        or data != pending.callback_data()
        or query.message.message_id != pending.message_id
        or (title, tuple(parts)) != (pending.active_title, pending.active_parts)
    ):
        with suppress(TelegramError):
            await query.answer(MESSAGES["INVALID_OR_STALE_ACTION"], show_alert=True)
        return
    if not await gate_callback(query, context):
        return

    drafts = users_data[user_id].drafts
    if opening or replacing:
        if replacing:
            draft_id = context.user_data.pop(K_DRAFT_REPLACEMENT).draft_id
        else:
            draft_id = data[len(CB_DRAFT_OPEN_PREFIX):]
        draft = drafts.get(draft_id)
        if not draft:
            await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
            return
        if opening and _has_active_draft(title, parts):
            pending = DraftReplacement(draft_id, title, tuple(parts), query.message.message_id)
            context.user_data[K_DRAFT_REPLACEMENT] = pending
            keyboard = InlineKeyboardMarkup(
                [[
                    InlineKeyboardButton(
                        MESSAGES["BUTTON_DRAFT_REPLACE"],
                        callback_data=pending.callback_data(),
                    ),
                    InlineKeyboardButton(MESSAGES["BUTTON_CANCEL"], callback_data=CB_DRAFT_BACK),
                ]]
            )
            await query.edit_message_text(
                MESSAGES["DRAFT_REPLACE_CONFIRM"].format(title=draft["title"]),
                reply_markup=keyboard,
            )
            return

        _set_active_draft(user_id, context, draft["title"], draft["parts"])
        await schedule_users_data_save(context)
        try:
            loaded_message = MESSAGES["DRAFT_LOADED"].format(title=draft["title"])
            await query.answer(truncate(loaded_message, CallbackQueryLimit.ANSWER_CALLBACK_QUERY_TEXT_LENGTH))
        except Exception:
            pass
        await _render_drafts_list(query, drafts)
    elif data.startswith(CB_DRAFT_DELETE_PREFIX):
        draft_id = data[len(CB_DRAFT_DELETE_PREFIX):]
        dval = drafts.pop(draft_id, None)
        await schedule_users_data_save(context)
        try:
            await query.answer(MESSAGES["DRAFT_DELETED"].format(title=(dval or {}).get("title", "")))
        except Exception:
            pass
        await _render_drafts_list(query, drafts)
    elif data == CB_DRAFT_BACK:
        if pending and pending.message_id == query.message.message_id:
            context.user_data.pop(K_DRAFT_REPLACEMENT, None)
        await _render_drafts_list(query, drafts)



async def draft_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    query = update.callback_query
    if query:
        if not await ensure_private(update, context):
            return ConversationHandler.END
        if not await gate_callback(query, context):
            return ENTER_BODY

    respond = query.edit_message_text if query else update.message.reply_text
    parts = get_draft_parts(context)
    if not parts:
        await respond(MESSAGES["DRAFT_EMPTY"], reply_markup=drafting_keyboard(context))
        return ENTER_BODY

    source = query or update.message
    default_mode = users_data[source.from_user.id].settings.get("default_publish_mode", "draft")
    await respond(
        MESSAGES["CHOOSE_PUBLICATION_OPTION"],
        reply_markup=publish_choice_keyboard(context, default_mode=default_mode),
    )
    return ENTER_PUBLISH_CHOICE


async def template_insert_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ENTER_BODY
    if not await ensure_private(update, context):
        return ENTER_BODY
    if not await gate_callback(query, context):
        return ENTER_BODY
    _, key = query.data.rsplit(":", 1)[0].split(":", 1)
    tpl = TEMPLATES.get(key)
    if tpl:
        if not await _append_draft_part(context, query.from_user.id, tpl):
            await query.edit_message_text(
                MESSAGES["DRAFT_TOO_LONG"].format(limit=MAX_DRAFT_CHARS),
                reply_markup=drafting_keyboard(context),
            )
            return ENTER_BODY
        await query.edit_message_text(
            f"📎 Inserted template '{key}'.", reply_markup=drafting_keyboard(context)
        )
    else:
        await query.edit_message_text("Template not found.", reply_markup=drafting_keyboard(context))
    return ENTER_BODY
