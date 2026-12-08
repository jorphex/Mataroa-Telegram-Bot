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
    CB_TOGGLEPUB_PREFIX,
    K_LIST_STATE,
    K_POSTS_CACHE,
    K_POSTS_CACHE_EVICT_JOB,
    K_POSTS_CACHE_REVISION,
    LIST_COOLDOWN_SEC,
    MESSAGES,
    POSTS_CACHE_TTL,
)
from handler_posts import submit_post_patch
from handler_state import (
    gate_callback,
    get_list_state,
    invalidate_posts_cache,
    resolve_managed_slug,
    resolve_post_action,
)
from handler_ui import build_list_message, build_manage_post_view
from handler_utils import (
    api_call,
    cooldown_ok,
    ensure_allowed,
    ensure_api_key_or_prompt,
    ensure_private,
    get_effective_preview_length,
    http_2xx,
    now_date_str,
    payload_ok,
    safe_chat_id,
    with_status,
)
from storage import save_users_data, users_data


async def _evict_posts_cache_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    cache = context.user_data.get(K_POSTS_CACHE)
    if cache is not None and cache.get("ts") == context.job.data:
        context.user_data.pop(K_POSTS_CACHE, None)
    if context.user_data.get(K_POSTS_CACHE_EVICT_JOB) is context.job:
        context.user_data.pop(K_POSTS_CACHE_EVICT_JOB, None)


def _schedule_posts_cache_eviction(context: ContextTypes.DEFAULT_TYPE, user_id: int, ts: float) -> None:
    old_job = context.user_data.pop(K_POSTS_CACHE_EVICT_JOB, None)
    if old_job is not None:
        with suppress(Exception):
            old_job.schedule_removal()
    job_queue = getattr(context, "job_queue", None)
    if job_queue is None:
        return
    with suppress(Exception):
        context.user_data[K_POSTS_CACHE_EVICT_JOB] = job_queue.run_once(
            _evict_posts_cache_job, POSTS_CACHE_TTL, user_id=user_id, data=ts
        )


async def fetch_posts_for_user(
    user_id: int, context: ContextTypes.DEFAULT_TYPE, *, chat_id: Optional[int] = None
) -> Tuple[Optional[List[dict]], Optional[httpx.Response]]:
    # Cache to reduce API calls
    cache = context.user_data.get(K_POSTS_CACHE)
    if cache is not None:
        if time.monotonic() - cache.get("ts", 0) < POSTS_CACHE_TTL:
            return cache.get("posts"), None
        context.user_data.pop(K_POSTS_CACHE, None)
    for _ in range(2):
        revision = context.user_data.get(K_POSTS_CACHE_REVISION, 0)
        response, data = await api_call("GET", users_data[user_id].api_key, context=context, chat_id=chat_id)
        if revision == context.user_data.get(K_POSTS_CACHE_REVISION, 0):
            break
    else:
        return None, None
    if isinstance(data, dict) and (http_2xx(response) or payload_ok(data)):
        data = data.get("post_list")
    elif not (http_2xx(response) and isinstance(data, list)):
        data = None
    if isinstance(data, list):
        ts = time.monotonic()
        context.user_data[K_POSTS_CACHE] = {"ts": ts, "posts": data}
        _schedule_posts_cache_eviction(context, user_id, ts)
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
        invalidate_posts_cache(context)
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
        slug = resolve_managed_slug(context, qd.split(":", 2)[2])
        if slug is None:
            await query.edit_message_text(MESSAGES["INVALID_OR_STALE_ACTION"])
            return
        post = next((p for p in posts if p.get("slug") == slug), None)
        if post is None:
            await query.edit_message_text(MESSAGES["POST_ACTION_STALE"])
            return
        text, markup = build_manage_post_view(post, slug, context)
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
    mode, _, token = query.data[len(CB_TOGGLEPUB_PREFIX):].partition(":")
    reference = resolve_post_action(context, token)
    if mode not in ("publish", "unpublish") or reference is None:
        await query.edit_message_text(MESSAGES["POST_ACTION_STALE"])
        return
    slug, fingerprint = reference
    payload = {"published_at": now_date_str() if mode == "publish" else None}
    await apply_publish_toggle(query, context, slug, payload, fingerprint=fingerprint)


async def apply_publish_toggle(
    query: Any, context: ContextTypes.DEFAULT_TYPE, slug: str, payload: dict, *, fingerprint: str
) -> None:
    user_id = query.from_user.id
    user = users_data[user_id]
    if await submit_post_patch(query, context, "togglepub", slug, payload, fingerprint=fingerprint) is None:
        return
    user.last_action = {}
    with suppress(Exception):
        await save_users_data()

    posts, _ = await fetch_posts_for_user(user_id, context, chat_id=safe_chat_id(query=query))
    if posts is None:
        with suppress(Exception):
            await query.edit_message_text(MESSAGES["TOGGLED_PUBLISH_STATE"])
        return
    text, markup = _render_list(posts, user_id, context)
    await query.edit_message_text(
        text, reply_markup=markup, disable_web_page_preview=True, parse_mode="MarkdownV2"
    )
