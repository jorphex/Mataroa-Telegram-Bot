from typing import Any, Optional

from telegram import Update
from telegram.ext import ContextTypes, ConversationHandler

from constants import (
    CB_CHOICE_DRAFT,
    CB_CHOICE_PUBLISH,
    CB_EDIT_PREFIX,
    CB_SUBMIT_POST,
    CB_SUBMIT_UPDATE,
    CONFIRM_POST,
    CONFIRM_UPDATE,
    ENTER_PUBLISH_CHOICE,
    ENTER_PUBLISH_CHOICE_UPDATE,
    ENTER_UPDATE_SLUG,
    ENTER_UPDATED_BODY,
    ENTER_UPDATED_TITLE,
    K_BODY,
    K_CURRENT_SLUG,
    K_FINAL_SLUG,
    K_POSTS_CACHE,
    K_PUBLISHED_AT,
    K_SLUG_SUGGESTED,
    K_SLUG_SYNC,
    K_TITLE,
    MESSAGES,
)
from handler_state import (
    _clear_active_draft,
    gate_callback,
    record_retry_action,
    resolve_token_to_slug,
)
from handler_ui import (
    cancel_keyboard,
    post_result_keyboard,
    preview_submit_keyboard,
    publish_choice_keyboard,
    render_create_preview,
    render_update_preview,
    retry_keyboard,
)
from handler_utils import (
    api_call,
    ensure_allowed,
    ensure_api_key_or_prompt,
    ensure_private,
    extract_message_text,
    get_preview_format,
    http_2xx,
    is_valid_slug,
    mdv2,
    now_date_str,
    payload_ok,
    post_details,
    safe_chat_id,
    save_users_data,
    slugify,
    truncate,
    with_status,
)
from storage import users_data


async def post_publish_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    if not await gate_callback(query, context):
        return ENTER_PUBLISH_CHOICE
    if query.data not in (CB_CHOICE_DRAFT, CB_CHOICE_PUBLISH):
        await query.answer(MESSAGES["INVALID_ACTION"])  # best effort
        return ENTER_PUBLISH_CHOICE
    choice = query.data
    published_at = None if choice == CB_CHOICE_DRAFT else now_date_str()
    context.user_data[K_PUBLISHED_AT] = published_at
    markdown = get_preview_format(query.from_user.id) == "markdown"
    preview = render_create_preview(
        context.user_data[K_TITLE], context.user_data[K_BODY], published_at, markdown=markdown
    )
    await query.edit_message_text(
        preview,
        parse_mode="MarkdownV2" if markdown else None,
        reply_markup=preview_submit_keyboard(CB_SUBMIT_POST),
    )
    return CONFIRM_POST


async def _submit_create_post(query: Any, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Submit a create-post request based on context state and render outcome in place."""
    user_id = query.from_user.id
    user = users_data[user_id]
    payload = {
        "title": context.user_data[K_TITLE],
        "body": context.user_data[K_BODY],
        "published_at": context.user_data.get(K_PUBLISHED_AT),
    }
    action = await record_retry_action(user, "create", payload=payload)

    chat_id = safe_chat_id(query=query)
    response, data = await api_call(
        "POST", user.api_key, payload=payload, context=context, chat_id=chat_id
    )
    success = http_2xx(response) or payload_ok(data)
    if success:
        slug = data.get("slug") if isinstance(data, dict) else None
        url = data.get("url") if isinstance(data, dict) else None
        # Clear draft after success
        _clear_active_draft(user_id, context)
        user.last_action = {}
        await save_users_data()
        context.user_data.pop(K_POSTS_CACHE, None)
        keyboard = post_result_keyboard(slug, url, context)
        published_status = "Published" if context.user_data.get(K_PUBLISHED_AT) else "Draft"
        if slug or url:
            await query.edit_message_text(
                MESSAGES["POST_CREATED_WITH_DETAILS"].format(slug=slug, status=published_status, url=url),
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        else:
            await query.edit_message_text(MESSAGES["POST_CREATED"], disable_web_page_preview=True)
    else:
        await query.edit_message_text(
            with_status(MESSAGES["FAILED_CREATE_POST"], response), reply_markup=retry_keyboard(action)
        )


async def confirm_post_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    if not await gate_callback(query, context):
        return CONFIRM_POST
    if query.data != CB_SUBMIT_POST:
        await query.answer(MESSAGES["INVALID_OR_STALE_ACTION"])  # best effort
        return CONFIRM_POST
    await _submit_create_post(query, context)
    return ConversationHandler.END


# ----- Update Post Flow -----
async def update_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return ConversationHandler.END
    await update.message.reply_text(
        MESSAGES["ENTER_UPDATE_SLUG_PROMPT"], reply_markup=cancel_keyboard()
    )
    return ENTER_UPDATE_SLUG


# New entry point for inline edit button.
async def inline_edit_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
    tok = query.data.split(CB_EDIT_PREFIX, 1)[1]
    slug = resolve_token_to_slug(context, tok)
    if not slug or not is_valid_slug(slug):
        await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
        return ConversationHandler.END
    return await _start_edit(update, context, user_id, slug)


async def enter_update_slug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_UPDATE_SLUG
    slug = update.message.text.strip()
    if not is_valid_slug(slug):
        await update.message.reply_text(MESSAGES["PROMPT_VALID_SLUG"], reply_markup=cancel_keyboard())
        return ENTER_UPDATE_SLUG
    return await _start_edit(update, context, update.message.from_user.id, slug)


async def _start_edit(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, slug: str):
    query = update.callback_query
    respond = query.edit_message_text if query else update.message.reply_text
    response, data = await api_call(
        "GET", users_data[user_id].api_key, slug=slug, context=context, chat_id=safe_chat_id(update)
    )
    post = post_details(response, data)
    if post is None:
        failure = "FAILED_FETCH_POST_DETAILS" if query else "FAILED_FETCH_POST_DETAILS_CHECK"
        await respond(with_status(MESSAGES[failure], response))
        return ConversationHandler.END

    context.user_data[K_CURRENT_SLUG] = slug
    context.user_data[K_SLUG_SYNC] = False
    title = post.get("title", "N/A")
    body = post.get("body", "N/A")
    message = (
        f"*{mdv2(MESSAGES['CURRENT_TITLE_LABEL'])}:*\n{mdv2(title)}\n\n"
        f"*{mdv2(MESSAGES['CURRENT_BODY_LABEL'])}:*\n{mdv2(truncate(body, 500))}\n\n"
        f"{mdv2(MESSAGES['ENTER_UPDATED_TITLE'])}"
    )
    await respond(message, parse_mode="MarkdownV2", reply_markup=cancel_keyboard())
    return ENTER_UPDATED_TITLE


async def enter_updated_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_UPDATED_TITLE
    updated_title = extract_message_text(update.message).strip()
    if not updated_title:
        await update.message.reply_text(MESSAGES["PROMPT_VALID_TITLE"], reply_markup=cancel_keyboard())
        return ENTER_UPDATED_TITLE
    context.user_data[K_TITLE] = updated_title
    # Slug sync suggestion
    current_slug = context.user_data[K_CURRENT_SLUG]
    suggested = slugify(updated_title)
    context.user_data[K_SLUG_SUGGESTED] = suggested
    note = ""
    if is_valid_slug(suggested) and current_slug != suggested:
        note = MESSAGES["SLUG_SUGGESTION_NOTE_MD"].format(current=mdv2(current_slug), suggested=mdv2(suggested))
    msg = mdv2(MESSAGES["ENTER_UPDATED_BODY"]) + note
    await update.message.reply_text(msg, reply_markup=cancel_keyboard(), parse_mode="MarkdownV2")
    return ENTER_UPDATED_BODY


async def enter_updated_body(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_UPDATED_BODY
    updated_body = extract_message_text(update.message)
    if not updated_body.strip():
        await update.message.reply_text(MESSAGES["PROMPT_VALID_CONTENT"], reply_markup=cancel_keyboard())
        return ENTER_UPDATED_BODY
    context.user_data[K_BODY] = updated_body
    user_id = update.message.from_user.id
    default_mode = users_data[user_id].settings.get("default_publish_mode", "draft")
    await update.message.reply_text(
        MESSAGES["CHOOSE_PUBLICATION_OPTION"],
        reply_markup=publish_choice_keyboard(default_mode=default_mode),
    )
    return ENTER_PUBLISH_CHOICE_UPDATE


async def update_publish_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    if not await gate_callback(query, context):
        return ENTER_PUBLISH_CHOICE_UPDATE
    if query.data not in (CB_CHOICE_DRAFT, CB_CHOICE_PUBLISH):
        await query.answer(MESSAGES["INVALID_ACTION"])  # best effort
        return ENTER_PUBLISH_CHOICE_UPDATE
    choice = query.data
    published_at = None if choice == CB_CHOICE_DRAFT else now_date_str()
    context.user_data[K_PUBLISHED_AT] = published_at
    current_slug = context.user_data[K_CURRENT_SLUG]
    suggested = _suggested_slug(context, current_slug)
    if suggested is None:
        context.user_data[K_SLUG_SYNC] = False
    await _show_update_preview(query, context, current_slug, suggested)
    return CONFIRM_UPDATE


async def toggle_slug_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return CONFIRM_UPDATE
    if not await ensure_private(update, context):
        return CONFIRM_UPDATE
    if not await gate_callback(query, context):
        return CONFIRM_UPDATE
    current_slug = context.user_data[K_CURRENT_SLUG]
    suggested = _suggested_slug(context, current_slug)
    if suggested is None:
        await query.answer(MESSAGES["SLUG_SUGGESTION_UNAVAILABLE"], show_alert=True)
        return CONFIRM_UPDATE
    context.user_data[K_SLUG_SYNC] = not context.user_data[K_SLUG_SYNC]
    await _show_update_preview(query, context, current_slug, suggested)
    return CONFIRM_UPDATE


def _suggested_slug(context: ContextTypes.DEFAULT_TYPE, current_slug: str) -> Optional[str]:
    suggested = context.user_data.get(K_SLUG_SUGGESTED, "")
    return suggested if suggested != current_slug and is_valid_slug(suggested) else None


async def _show_update_preview(
    query: Any, context: ContextTypes.DEFAULT_TYPE, current_slug: str, suggested: Optional[str]
) -> None:
    markdown = get_preview_format(query.from_user.id) == "markdown"
    slug_sync = context.user_data[K_SLUG_SYNC]
    preview = render_update_preview(
        context.user_data[K_TITLE],
        context.user_data[K_BODY],
        context.user_data[K_PUBLISHED_AT],
        current_slug,
        suggested or current_slug,
        slug_sync,
        markdown=markdown,
    )
    await query.edit_message_text(
        preview,
        parse_mode="MarkdownV2" if markdown else None,
        reply_markup=preview_submit_keyboard(CB_SUBMIT_UPDATE, include_slug_sync=suggested is not None),
    )
    context.user_data[K_FINAL_SLUG] = suggested if slug_sync else current_slug


async def _submit_update_post(query: Any, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Submit an update-post request based on context state and render outcome in place."""
    user_id = query.from_user.id
    user = users_data[user_id]
    slug = context.user_data[K_CURRENT_SLUG]
    payload = {
        "title": context.user_data[K_TITLE],
        "body": context.user_data[K_BODY],
        "published_at": context.user_data.get(K_PUBLISHED_AT),
    }
    final_slug = context.user_data.get(K_FINAL_SLUG, slug)
    if not is_valid_slug(final_slug or ""):
        final_slug = slug
    if final_slug and final_slug != slug:
        payload["slug"] = final_slug

    action = await record_retry_action(user, "update", slug=slug, payload=payload)

    chat_id = safe_chat_id(query=query)
    response, data = await api_call(
        "PATCH", user.api_key, slug=slug, payload=payload, context=context, chat_id=chat_id
    )
    success = http_2xx(response) or payload_ok(data)
    if success:
        context.user_data.pop(K_POSTS_CACHE, None)
        url = data.get("url") if isinstance(data, dict) else None
        new_slug = data.get("slug", final_slug) if isinstance(data, dict) else final_slug
        keyboard = post_result_keyboard(new_slug, url, context)
        try:
            await query.edit_message_text(
                MESSAGES["POST_UPDATED_WITH_DETAILS"].format(slug=new_slug, url=url), reply_markup=keyboard, disable_web_page_preview=True
            )
        except Exception:
            pass
        # Clear last action on success
        try:
            user.last_action = {}
            await save_users_data()
        except Exception:
            pass
    else:
        await query.edit_message_text(
            with_status(MESSAGES["FAILED_UPDATE_POST"], response), reply_markup=retry_keyboard(action)
        )


async def confirm_update_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    if not await gate_callback(query, context):
        return CONFIRM_UPDATE
    if query.data != CB_SUBMIT_UPDATE:
        await query.answer(MESSAGES["INVALID_OR_STALE_ACTION"])  # best effort
        return CONFIRM_UPDATE
    await _submit_update_post(query, context)
    return ConversationHandler.END
