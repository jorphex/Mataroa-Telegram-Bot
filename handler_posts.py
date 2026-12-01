from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from telegram import Update
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import ContextTypes, ConversationHandler

from constants import (
    CB_CHOICE_DRAFT,
    CB_CHOICE_PUBLISH,
    CB_EDIT_PREFIX,
    CB_POST_RICH_PREVIEW,
    CB_SLUGSYNC,
    CB_SUBMIT_POST,
    CB_SUBMIT_UPDATE,
    CB_UPDATE_CHOICE_DRAFT,
    CB_UPDATE_CHOICE_PUBLISH,
    CB_UPDATE_RICH_PREVIEW,
    CONFIRM_POST,
    CONFIRM_UPDATE,
    ENTER_BODY,
    ENTER_PUBLISH_CHOICE,
    ENTER_PUBLISH_CHOICE_UPDATE,
    ENTER_UPDATE_SLUG,
    ENTER_UPDATED_BODY,
    ENTER_UPDATED_TITLE,
    K_PENDING_POST_PREVIEW,
    K_POST_PREVIEW,
    K_TITLE,
    K_UPDATE_EDIT,
    K_UPDATE_PROMPT_ID,
    MESSAGES,
)
from handler_state import (
    PostPreview,
    RetryStateSaveError,
    _clear_active_draft,
    begin_workflow,
    end_workflow,
    gate_callback,
    get_draft_parts,
    invalidate_posts_cache,
    matching_post_preview,
    post_fingerprint,
    prepare_post_patch,
    record_retry_action,
    resolve_post_action,
    retry_state_lock,
    set_post_preview,
)
from handler_ui import (
    cancel_keyboard,
    drafting_keyboard,
    post_result_keyboard,
    preview_submit_keyboard,
    publish_choice_keyboard,
    render_create_preview,
    render_update_preview,
    retry_keyboard,
)
from handler_utils import (
    api_call,
    definite_write_rejection,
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
    telegram_edit_unchanged,
    telegram_request_not_sent,
    truncate,
    with_status,
)
from storage import users_data


@dataclass
class PostEdit:
    api_key: str = field(repr=False)
    slug: str
    fingerprint: str
    title: str = ""
    body: str = ""


async def post_publish_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    if not await gate_callback(query, context):
        return None
    choice = query.data.rsplit(":", 1)[0]
    if choice not in (CB_CHOICE_DRAFT, CB_CHOICE_PUBLISH):
        await query.answer(MESSAGES["INVALID_ACTION"])  # best effort
        return ENTER_PUBLISH_CHOICE
    parts = get_draft_parts(context)
    if not parts:
        await query.edit_message_text(MESSAGES["DRAFT_EMPTY"], reply_markup=drafting_keyboard(context))
        return ENTER_BODY
    published_at = None if choice == CB_CHOICE_DRAFT else now_date_str()
    preview = PostPreview(
        api_key=users_data[query.from_user.id].api_key,
        title=context.user_data[K_TITLE],
        body="\n".join(parts),
        published_at=published_at,
    )
    await _show_post_preview(query, context, preview)
    return CONFIRM_POST


async def _submit_create_post(
    query: Any, context: ContextTypes.DEFAULT_TYPE, payload: dict
) -> None:
    """Submit a confirmed create payload and render the outcome in place."""
    user_id = query.from_user.id
    user = users_data[user_id]
    async with retry_state_lock(context):
        action = await record_retry_action(user_id, "create", payload=payload)

    chat_id = safe_chat_id(query=query)
    response, data = await api_call(
        "POST", user.api_key, payload=payload, context=context, chat_id=chat_id
    )
    success = http_2xx(response) or payload_ok(data)
    if success:
        slug = data.get("slug") if isinstance(data, dict) else None
        url = data.get("url") if isinstance(data, dict) else None
        if user.draft_title == payload["title"] and "\n".join(user.draft_parts) == payload["body"]:
            _clear_active_draft(user_id, context)
        user.last_action = {}
        await save_users_data()
        invalidate_posts_cache(context)
        published = bool(payload["published_at"])
        keyboard = post_result_keyboard(slug, url, context, published=published)
        published_status = "Published" if published else "Draft"
        if slug or url:
            await query.edit_message_text(
                MESSAGES["POST_CREATED_WITH_DETAILS"].format(slug=slug, status=published_status, url=url),
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        else:
            await query.edit_message_text(MESSAGES["POST_CREATED"], disable_web_page_preview=True)
    elif definite_write_rejection(response):
        action["rejected"] = True
        await save_users_data()
        await query.edit_message_text(
            with_status(MESSAGES["FAILED_CREATE_POST"], response), reply_markup=retry_keyboard(action)
        )
    else:
        invalidate_posts_cache(context)
        await query.edit_message_text(with_status(MESSAGES["CREATE_OUTCOME_UNKNOWN"], response))


async def confirm_post_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    updating = query.data.partition(":")[0] == CB_SUBMIT_UPDATE
    if updating:
        preview = await matching_update_preview(query, context, CB_SUBMIT_UPDATE)
    else:
        preview = await matching_post_preview(query, context, CB_SUBMIT_POST)
    if preview is None or not await gate_callback(query, context):
        return None
    del context.user_data[K_POST_PREVIEW]
    try:
        if preview.slug is None:
            await _submit_create_post(query, context, preview.payload())
        else:
            await _submit_update_post(query, context, preview.slug, preview.payload(), fingerprint=preview.fingerprint)
    except RetryStateSaveError:
        context.user_data[K_POST_PREVIEW] = preview
        with suppress(TelegramError):
            await context.bot.send_message(update.effective_chat.id, MESSAGES["POST_ATTEMPT_SAVE_FAILED"])
        return None
    end_workflow(context)
    return ConversationHandler.END


# ----- Update Post Flow -----
async def _update_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, *, parse_mode: str | None = None
) -> None:
    query = update.callback_query
    options = {"reply_markup": cancel_keyboard(context), "parse_mode": parse_mode}
    if query:
        await query.edit_message_text(text, **options)
        prompt_id = query.message.message_id
    else:
        prompt = await update.message.reply_text(text, **options)
        prompt_id = prompt.message_id
    context.user_data[K_UPDATE_PROMPT_ID] = prompt_id


async def update_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return None
    if not await ensure_private(update, context):
        return None
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return None
    begin_workflow(context, users_data[user_id].api_key)
    await _update_prompt(update, context, MESSAGES["ENTER_UPDATE_SLUG_PROMPT"])
    return ENTER_UPDATE_SLUG


# New entry point for inline edit button.
async def inline_edit_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return None
    if not await ensure_private(update, context):
        return None
    if not await gate_callback(query, context):
        return None
    # Ensure API key configured
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return None
    tok = query.data.split(CB_EDIT_PREFIX, 1)[1]
    reference = resolve_post_action(context, tok)
    if reference is None:
        await query.edit_message_text(MESSAGES["POST_ACTION_STALE"])
        return None
    slug, fingerprint = reference
    return await _start_edit(update, context, user_id, slug, expected_fingerprint=fingerprint)


async def enter_update_slug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_UPDATE_SLUG
    slug = update.message.text.strip()
    if not is_valid_slug(slug):
        await _update_prompt(update, context, MESSAGES["PROMPT_VALID_SLUG"])
        return ENTER_UPDATE_SLUG
    return await _start_edit(update, context, update.message.from_user.id, slug)


async def _start_edit(
    update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, slug: str,
    *, expected_fingerprint: str | None = None,
):
    query = update.callback_query
    respond = query.edit_message_text if query else update.message.reply_text
    api_key = users_data[user_id].api_key
    response, data = await api_call(
        "GET", api_key, slug=slug, context=context, chat_id=safe_chat_id(update)
    )
    post = post_details(response, data)
    fingerprint = post_fingerprint(post, slug=slug) if http_2xx(response) else None
    if expected_fingerprint is not None and fingerprint != expected_fingerprint:
        invalidate_posts_cache(context)
        await respond(MESSAGES["POST_ACTION_STALE"])
        return None
    if fingerprint is None:
        failure = "FAILED_FETCH_POST_DETAILS" if query else "FAILED_FETCH_POST_DETAILS_CHECK"
        await respond(with_status(MESSAGES[failure], response))
        end_workflow(context)
        return ConversationHandler.END

    if query:
        begin_workflow(context, api_key)
    context.user_data[K_UPDATE_EDIT] = PostEdit(api_key=api_key, slug=slug, fingerprint=fingerprint)
    title = post.get("title", "N/A")
    body = post.get("body", "N/A")
    message = (
        f"*{mdv2(MESSAGES['CURRENT_TITLE_LABEL'])}:*\n{mdv2(title)}\n\n"
        f"*{mdv2(MESSAGES['CURRENT_BODY_LABEL'])}:*\n{mdv2(truncate(body, 500))}\n\n"
        f"{mdv2(MESSAGES['ENTER_UPDATED_TITLE'])}"
    )
    await _update_prompt(update, context, message, parse_mode="MarkdownV2")
    return ENTER_UPDATED_TITLE


async def enter_updated_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_UPDATED_TITLE
    updated_title = extract_message_text(update.message).strip()
    if not updated_title:
        await _update_prompt(update, context, MESSAGES["PROMPT_VALID_TITLE"])
        return ENTER_UPDATED_TITLE
    edit = context.user_data[K_UPDATE_EDIT]
    edit.title = updated_title
    # Slug sync suggestion
    current_slug = edit.slug
    suggested = slugify(updated_title)
    note = ""
    if is_valid_slug(suggested) and current_slug != suggested:
        note = MESSAGES["SLUG_SUGGESTION_NOTE_MD"].format(current=mdv2(current_slug), suggested=mdv2(suggested))
    msg = mdv2(MESSAGES["ENTER_UPDATED_BODY"]) + note
    await _update_prompt(update, context, msg, parse_mode="MarkdownV2")
    return ENTER_UPDATED_BODY


async def enter_updated_body(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_UPDATED_BODY
    updated_body = extract_message_text(update.message)
    if not updated_body.strip():
        await _update_prompt(update, context, MESSAGES["PROMPT_VALID_CONTENT"])
        return ENTER_UPDATED_BODY
    context.user_data[K_UPDATE_EDIT].body = updated_body
    user_id = update.message.from_user.id
    default_mode = users_data[user_id].settings.get("default_publish_mode", "draft")
    await update.message.reply_text(
        MESSAGES["CHOOSE_PUBLICATION_OPTION"],
        reply_markup=publish_choice_keyboard(context, default_mode=default_mode, updating=True),
    )
    return ENTER_PUBLISH_CHOICE_UPDATE


async def update_publish_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    if not await gate_callback(query, context):
        return None
    choice = query.data.rsplit(":", 1)[0]
    if choice not in (CB_UPDATE_CHOICE_DRAFT, CB_UPDATE_CHOICE_PUBLISH):
        await query.answer(MESSAGES["INVALID_ACTION"])  # best effort
        return ENTER_PUBLISH_CHOICE_UPDATE
    edit = context.user_data[K_UPDATE_EDIT]
    if edit.api_key != users_data[query.from_user.id].api_key:
        await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
        return ConversationHandler.END
    suggested = slugify(edit.title)
    preview = PostPreview(
        api_key=edit.api_key,
        title=edit.title,
        body=edit.body,
        published_at=None if choice == CB_UPDATE_CHOICE_DRAFT else now_date_str(),
        slug=edit.slug,
        suggested_slug=suggested if suggested != edit.slug and is_valid_slug(suggested) else None,
        fingerprint=edit.fingerprint,
    )
    await _show_post_preview(query, context, preview)
    return CONFIRM_UPDATE


async def toggle_slug_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return CONFIRM_UPDATE
    if not await ensure_private(update, context):
        return CONFIRM_UPDATE
    preview = await matching_update_preview(query, context, CB_SLUGSYNC)
    if preview is None or not preview.suggested_slug or not await gate_callback(query, context):
        return CONFIRM_UPDATE
    await _show_post_preview(query, context, replace(preview, slug_sync=not preview.slug_sync))
    return CONFIRM_UPDATE


async def matching_update_preview(
    query: Any, context: ContextTypes.DEFAULT_TYPE, action: str,
) -> PostPreview | None:
    pending = context.user_data.get(K_PENDING_POST_PREVIEW)
    preview = await matching_post_preview(query, context, action)
    if pending and preview and pending is not preview and pending.api_key == preview.api_key:
        if await gate_callback(query, context):
            # A button from the old card refreshes the preview without approving it.
            await _show_post_preview(query, context, pending)
        return None
    return preview


async def _show_post_preview(
    query: Any, context: ContextTypes.DEFAULT_TYPE, preview: PostPreview
) -> None:
    markdown = get_preview_format(query.from_user.id) == "markdown"
    if preview.slug is None:
        text = render_create_preview(preview.title, preview.body, preview.published_at, markdown=markdown)
        markup = preview_submit_keyboard(context, preview, CB_SUBMIT_POST, rich_callback=CB_POST_RICH_PREVIEW)
    else:
        text = render_update_preview(
            preview.title,
            preview.body,
            preview.published_at,
            preview.slug,
            preview.suggested_slug or preview.slug,
            preview.slug_sync,
            markdown=markdown,
        )
        markup = preview_submit_keyboard(context, preview, CB_SUBMIT_UPDATE, rich_callback=CB_UPDATE_RICH_PREVIEW)
    try:
        await query.edit_message_text(text, parse_mode="MarkdownV2" if markdown else None, reply_markup=markup)
    except BadRequest as error:
        if not telegram_edit_unchanged(error):
            raise
    except NetworkError as error:
        if telegram_request_not_sent(error):
            raise
        set_post_preview(context, preview, acknowledged=False)
        return
    set_post_preview(context, preview, acknowledged=True)


async def _submit_update_post(
    query: Any, context: ContextTypes.DEFAULT_TYPE, slug: str, payload: dict, *, fingerprint: str | None
) -> None:
    """Submit a confirmed update payload and render the outcome in place."""
    if fingerprint is None:
        await query.edit_message_text(MESSAGES["POST_ACTION_STALE"])
        return
    user = users_data[query.from_user.id]
    data = await submit_post_patch(query, context, "update", slug, payload, fingerprint=fingerprint)
    if data is None:
        return

    url = data.get("url")
    new_slug = data.get("slug", payload.get("slug", slug))
    keyboard = post_result_keyboard(new_slug, url, context, published=bool(payload["published_at"]))
    with suppress(Exception):
        await query.edit_message_text(
            MESSAGES["POST_UPDATED_WITH_DETAILS"].format(slug=new_slug, url=url),
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
    user.last_action = {}
    with suppress(Exception):
        await save_users_data()


async def submit_post_patch(
    query: Any,
    context: ContextTypes.DEFAULT_TYPE,
    action_type: Literal["update", "togglepub"],
    slug: str,
    payload: dict,
    *,
    fingerprint: str,
) -> dict | None:
    """Verify and patch the post, returning its details on success."""
    user_id = query.from_user.id
    user = users_data[user_id]
    action = await prepare_post_patch(
        context, user_id, action_type, slug, payload, fingerprint, chat_id=safe_chat_id(query=query)
    )
    if action is None:
        invalidate_posts_cache(context)
        await query.edit_message_text(MESSAGES["POST_ACTION_STALE"])
        return None
    response, data = await api_call(
        "PATCH", user.api_key, slug=slug, payload=payload, retry=False
    )
    if http_2xx(response) or payload_ok(data):
        invalidate_posts_cache(context)
        return data if isinstance(data, dict) else {}

    if action_type == "update":
        failed, unknown = MESSAGES["FAILED_UPDATE_POST"], MESSAGES["UPDATE_OUTCOME_UNKNOWN"]
    else:
        failed, unknown = MESSAGES["FAILED_TOGGLE_PUBLISH"], MESSAGES["PUBLISH_OUTCOME_UNKNOWN"]
    rejected = definite_write_rejection(response)
    if response is not None and rejected and response.status_code not in (404, 410):
        action["rejected"] = True
        await save_users_data()
        await query.edit_message_text(with_status(failed, response), reply_markup=retry_keyboard(action))
    else:
        invalidate_posts_cache(context)
        await query.edit_message_text(with_status(failed if rejected else unknown, response))
    return None
