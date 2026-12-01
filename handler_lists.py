import time
from contextlib import suppress
from typing import Any, List, Optional, Tuple

import httpx
from telegram import Update
from telegram.ext import ContextTypes

from constants import (
    CB_LIST_FILTER_PREFIX,
    CB_LIST_PAGE_PREFIX,
    CB_LIST_PREFIX,
    CB_LIST_REFRESH,
    K_LIST_STATE,
    K_POSTS_CACHE,
    LIST_COOLDOWN_SEC,
    MESSAGES,
    POSTS_CACHE_TTL,
)
from handler_state import (
    gate_callback,
    get_list_state,
    record_retry_action,
    resolve_token_to_slug,
)
from handler_ui import build_list_message, build_manage_post_view, retry_keyboard
from handler_utils import (
    api_call,
    cooldown_ok,
    ensure_allowed,
    ensure_api_key_or_prompt,
    ensure_private,
    get_effective_preview_length,
    http_2xx,
    is_valid_slug,
    now_date_str,
    payload_ok,
    post_details,
    safe_chat_id,
    with_status,
)
from storage import save_users_data, users_data


async def fetch_posts_for_user(
    user_id: int, context: ContextTypes.DEFAULT_TYPE, *, chat_id: Optional[int] = None
) -> Tuple[Optional[List[dict]], Optional[httpx.Response]]:
    api_key = users_data[user_id].api_key
    # Cache to reduce API calls
    cache = context.user_data.get(K_POSTS_CACHE)
    if cache and time.monotonic() - cache.get("ts", 0) < POSTS_CACHE_TTL:
        return cache.get("posts"), None
    response, data = await api_call("GET", api_key, context=context, chat_id=chat_id)
    if isinstance(data, dict) and (http_2xx(response) or payload_ok(data)):
        data = data.get("post_list")
    elif not (http_2xx(response) and isinstance(data, list)):
        data = None
    if isinstance(data, list):
        context.user_data[K_POSTS_CACHE] = {"ts": time.monotonic(), "posts": data}
        return data, response
    return None, response


async def _list_command_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[int]:
    if not await ensure_allowed(update, context):
        return None
    if not await ensure_private(update, context):
        return None
    if not cooldown_ok(context, key="list", threshold=LIST_COOLDOWN_SEC):
        await update.message.reply_text(MESSAGES["PLEASE_WAIT"])
        return None
    return await ensure_api_key_or_prompt(update, context)


def _render_list(posts: List[dict], user_id: int, context: ContextTypes.DEFAULT_TYPE):
    state = get_list_state(context)
    text, markup, page_used = build_list_message(
        posts,
        state.get("filter", "all"),
        state.get("page", 1),
        state.get("query"),
        get_effective_preview_length(user_id),
        context,
    )
    state["page"] = page_used
    return text, markup


async def _send_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    *,
    filter_mode: str = "all",
    search: Optional[str] = None,
) -> None:
    posts, response = await fetch_posts_for_user(user_id, context, chat_id=safe_chat_id(update))
    if posts is None:
        await update.message.reply_text(with_status(MESSAGES["FAILED_FETCH_POSTS"], response))
        return
    context.user_data[K_LIST_STATE] = {"filter": filter_mode, "page": 1, "query": search}
    text, markup = _render_list(posts, user_id, context)
    await update.message.reply_text(
        text, reply_markup=markup, disable_web_page_preview=True, parse_mode="MarkdownV2"
    )


async def list_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = await _list_command_user(update, context)
    if user_id is None:
        return
    mode = context.args[0].lower() if context.args else "all"
    if mode not in ("all", "published", "drafts"):
        mode = "all"
    await _send_list(update, context, user_id, filter_mode=mode)


async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = await _list_command_user(update, context)
    if user_id is None:
        return
    if not context.args:
        await update.message.reply_text(MESSAGES["USAGE_SEARCH"])
        return
    await _send_list(update, context, user_id, search=" ".join(context.args).strip())


async def list_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle pagination/filter interactions in the posts list view."""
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
    qd = query.data
    if qd == CB_LIST_REFRESH:
        context.user_data.pop(K_POSTS_CACHE, None)
    chat_id = safe_chat_id(query=query)
    posts, response = await fetch_posts_for_user(user_id, context, chat_id=chat_id)
    if posts is None:
        await query.edit_message_text(with_status(MESSAGES["FAILED_FETCH_POSTS"], response))
        return
    state = get_list_state(context)
    if qd.startswith(CB_LIST_FILTER_PREFIX):
        state["filter"] = qd[len(CB_LIST_FILTER_PREFIX):]
        state["page"] = 1
    elif qd.startswith(CB_LIST_PAGE_PREFIX):
        suffix = qd[len(CB_LIST_PAGE_PREFIX):]
        if suffix == "next":
            state["page"] = state.get("page", 1) + 1
        elif suffix == "prev":
            state["page"] = max(1, state.get("page", 1) - 1)
    elif qd.startswith(f"{CB_LIST_PREFIX}manage:"):
        tok = qd.split(":", 2)[2]
        slug = resolve_token_to_slug(context, tok) if tok else None
        if not slug or not is_valid_slug(slug):
            await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
            return
        post = next((p for p in posts if p.get("slug") == slug), None)
        text, markup = build_manage_post_view(post or {}, slug, context)
        await query.edit_message_text(
            text,
            parse_mode="MarkdownV2",
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        return
    text, markup = _render_list(posts, user_id, context)
    await query.edit_message_text(
        text, reply_markup=markup, disable_web_page_preview=True, parse_mode="MarkdownV2"
    )


async def toggle_publish_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
    api_key = users_data[user_id].api_key
    tok = query.data.split(":", 1)[1]
    slug = resolve_token_to_slug(context, tok)
    if not slug or not is_valid_slug(slug):
        await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
        return
    chat_id = safe_chat_id(query=query)
    response, data = await api_call("GET", api_key, slug=slug, context=context, chat_id=chat_id)
    post = post_details(response, data)
    if post is None:
        await query.edit_message_text(with_status(MESSAGES["FAILED_FETCH_FOR_TOGGLE"], response))
        return
    payload = {"published_at": None if post.get("published_at") else now_date_str()}
    await apply_publish_toggle(query, context, user_id, slug, payload)


async def apply_publish_toggle(
    query: Any, context: ContextTypes.DEFAULT_TYPE, user_id: int, slug: str, payload: dict
) -> None:
    user = users_data[user_id]
    action = await record_retry_action(user, "togglepub", slug=slug, payload=payload)

    chat_id = safe_chat_id(query=query)
    response, data = await api_call(
        "PATCH", user.api_key, slug=slug, payload=payload, context=context, chat_id=chat_id
    )
    if not (http_2xx(response) or payload_ok(data)):
        with suppress(Exception):
            await query.edit_message_text(
                with_status(MESSAGES["FAILED_TOGGLE_PUBLISH"], response), reply_markup=retry_keyboard(action)
            )
        return

    context.user_data.pop(K_POSTS_CACHE, None)
    user.last_action = {}
    with suppress(Exception):
        await save_users_data()

    posts, _ = await fetch_posts_for_user(user_id, context, chat_id=chat_id)
    if posts is None:
        with suppress(Exception):
            await query.edit_message_text(MESSAGES["TOGGLED_PUBLISH_STATE"])
        return
    text, markup = _render_list(posts, user_id, context)
    await query.edit_message_text(
        text, reply_markup=markup, disable_web_page_preview=True, parse_mode="MarkdownV2"
    )
