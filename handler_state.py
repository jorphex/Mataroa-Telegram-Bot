import asyncio
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Collection
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from telegram.ext import ContextTypes

from constants import (
    CB_RETRY_PREFIX,
    K_API_KEY_PROMPT_ID,
    K_BODY_PARTS,
    K_DELETE_CONFIRMATION,
    K_DELETE_SLUG_PROMPT_ID,
    K_DRAFT_REPLACEMENT,
    K_LIST_STATE,
    K_PENDING_POST_PREVIEW,
    K_POST_PREVIEW,
    K_POST_TOKENS,
    K_POST_TOKENS_BY_SLUG,
    K_POSTS_CACHE,
    K_POSTS_CACHE_EVICT_JOB,
    K_POSTS_CACHE_REVISION,
    K_TITLE,
    K_UNDO_STACK,
    K_UPDATE_EDIT,
    K_UPDATE_PROMPT_ID,
    K_WORKFLOW,
    MAX_POST_TOKENS,
    MESSAGES,
)
from handler_utils import api_call, cooldown_ok, http_2xx, is_valid_slug
from storage import save_users_data, trim_saved_drafts, users_data

logger = logging.getLogger(__name__)


class RetryStateSaveError(OSError):
    """The operation could not be recorded before a request was sent."""


class RetryAction(dict[str, Any]):
    # Telegram delivery is tracked in memory. Only the action fields go into users.json.
    def __init__(self, **fields: Any) -> None:
        super().__init__(**fields)
        self.needs_notice = False
        self.notice_lock = asyncio.Lock()
        self.notice_scheduled = False


@dataclass(frozen=True)
class Workflow:
    api_key: str | None = field(repr=False)
    token: str = field(default_factory=lambda: f"w.{secrets.token_hex(8)}")


def end_workflow(context: ContextTypes.DEFAULT_TYPE) -> None:
    for key in (
        K_WORKFLOW, K_API_KEY_PROMPT_ID, K_UPDATE_EDIT, K_POST_PREVIEW, K_PENDING_POST_PREVIEW, K_DRAFT_REPLACEMENT,
        K_DELETE_CONFIRMATION, K_DELETE_SLUG_PROMPT_ID, K_UPDATE_PROMPT_ID,
    ):
        context.user_data.pop(key, None)


def begin_workflow(context: ContextTypes.DEFAULT_TYPE, api_key: str | None = None) -> None:
    end_workflow(context)
    context.user_data[K_WORKFLOW] = Workflow(api_key)


def workflow_callback_data(context: ContextTypes.DEFAULT_TYPE, action: str) -> str:
    return f"{action}:{context.user_data[K_WORKFLOW].token}"


def invalidate_posts_cache(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(K_POSTS_CACHE, None)
    evict_job = context.user_data.pop(K_POSTS_CACHE_EVICT_JOB, None)
    if evict_job is not None:
        with suppress(Exception):
            evict_job.schedule_removal()
    context.user_data[K_POSTS_CACHE_REVISION] = context.user_data.get(K_POSTS_CACHE_REVISION, 0) + 1


@dataclass(frozen=True)
class PostPreview:
    api_key: str = field(repr=False)
    title: str
    body: str
    published_at: str | None
    slug: str | None = None
    suggested_slug: str | None = None
    slug_sync: bool = False
    fingerprint: str | None = None
    preview_id: str = field(init=False, default_factory=lambda: secrets.token_hex(8))

    def callback_data(self, action: str) -> str:
        return f"{action}:{self.preview_id}"

    def payload(self) -> dict[str, Any]:
        payload = {"title": self.title, "body": self.body, "published_at": self.published_at}
        if self.slug_sync and self.suggested_slug:
            payload["slug"] = self.suggested_slug
        return payload


def set_post_preview(
    context: ContextTypes.DEFAULT_TYPE, preview: PostPreview, *, acknowledged: bool
) -> None:
    if acknowledged:
        context.user_data[K_POST_PREVIEW] = preview
        context.user_data.pop(K_PENDING_POST_PREVIEW, None)
    else:
        context.user_data[K_PENDING_POST_PREVIEW] = preview


async def matching_post_preview(
    query: Any, context: ContextTypes.DEFAULT_TYPE, action: str
) -> PostPreview | None:
    user = users_data.get(query.from_user.id)
    if user:
        pending = context.user_data.get(K_PENDING_POST_PREVIEW)
        if pending and pending.api_key == user.api_key and query.data == pending.callback_data(action):
            # This token was only sent with the proposed preview.
            set_post_preview(context, pending, acknowledged=True)
            return pending
        preview = context.user_data.get(K_POST_PREVIEW)
        if preview and preview.api_key == user.api_key and query.data == preview.callback_data(action):
            return preview
    with suppress(Exception):
        await query.answer(MESSAGES["INVALID_OR_STALE_ACTION"], show_alert=True)
    return None


async def record_retry_action(user_id: int, action_type: str, **details: Any) -> RetryAction:
    action = RetryAction(type=action_type, retry_id=secrets.token_hex(8), **details)
    try:
        await save_users_data(updated_retry=(user_id, action))
    except Exception as exc:
        raise RetryStateSaveError(*exc.args) from exc
    return action


async def persist_retry_action(user_id: int, action: dict) -> bool:
    """Persist a retry record while the caller holds the user's retry lock."""
    update = (user_id, action)
    try:
        try:
            await save_users_data(updated_retry=update)
        except OSError:
            # Replaying the same replacement under the retry lock is idempotent.
            await save_users_data(updated_retry=update)
    except Exception:
        logger.exception("Failed to persist retry state")
        return False
    return True


async def restore_retry_action(user_id: int, action: dict) -> bool:
    saved = await persist_retry_action(user_id, action)
    if not saved:
        users_data[user_id].last_action = action
    return saved


def retry_state_lock(context: ContextTypes.DEFAULT_TYPE) -> asyncio.Lock:
    return context.user_data.setdefault("retry_state_lock", asyncio.Lock())


async def prepare_post_patch(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    action_type: str,
    slug: str,
    payload: dict,
    fingerprint: str,
    *,
    chat_id: int | None,
) -> dict | None:
    user = users_data[user_id]
    response, post = await api_call("GET", user.api_key, slug=slug, retry=False, context=context, chat_id=chat_id)
    if not http_2xx(response) or post_fingerprint(post, slug=slug) != fingerprint:
        return None

    async with retry_state_lock(context):
        previous_action = user.last_action
        action = await record_retry_action(user_id, action_type, slug=slug, payload=payload, fingerprint=fingerprint)
        matched = False
        try:
            response, post = await api_call("GET", user.api_key, slug=slug, retry=False)
            matched = http_2xx(response) and post_fingerprint(post, slug=slug) == fingerprint
            return action if matched else None
        finally:
            if not matched and user.last_action is action:
                await restore_retry_action(user_id, previous_action)


def retry_callback_data(action_type: str, retry_id: str) -> str:
    return f"{CB_RETRY_PREFIX}{action_type}:{retry_id}"


def _new_short_id(existing: Collection[str], *, prefix: str = "") -> str:
    # 8-char base36 token
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    while True:
        n = secrets.randbits(40)
        s = ""
        while n:
            n, r = divmod(n, 36)
            s = alphabet[r] + s
        token = prefix + s.rjust(8, "0")
        if token not in existing:
            return token


def post_fingerprint(post: object, *, slug: str | None = None) -> str | None:
    if not isinstance(post, dict) or (slug is not None and post.get("slug") != slug):
        return None
    title, body, published_at = post.get("title"), post.get("body"), post.get("published_at")
    if not isinstance(title, str) or not isinstance(body, str) or "published_at" not in post:
        return None
    if published_at is not None and not isinstance(published_at, str):
        return None
    # Mataroa exposes no immutable post ID or conditional write.
    snapshot = json.dumps((title, body, published_at), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(snapshot.encode("ascii")).hexdigest()


def token_for_slug(context: ContextTypes.DEFAULT_TYPE, slug: str, *, fingerprint: str | None = None) -> str:
    slug_to_token = context.user_data.setdefault(K_POST_TOKENS_BY_SLUG, {})
    token_to_post = context.user_data.setdefault(K_POST_TOKENS, {})
    slot = (slug, fingerprint is not None)
    target = (slug, fingerprint)
    token = slug_to_token.get(slot)
    if token_to_post.get(token) != target:
        token_to_post.pop(token, None)
        token = _new_short_id(token_to_post, prefix="p.")
        token_to_post[token] = target
        slug_to_token[slot] = token
        while len(token_to_post) > MAX_POST_TOKENS:
            oldest_token, oldest_target = next(iter(token_to_post.items()))
            del token_to_post[oldest_token]
            oldest_slot = (oldest_target[0], oldest_target[1] is not None)
            if slug_to_token.get(oldest_slot) == oldest_token:
                del slug_to_token[oldest_slot]
    return token


def resolve_managed_slug(context: ContextTypes.DEFAULT_TYPE, token_or_slug: str) -> str | None:
    target = context.user_data.get(K_POST_TOKENS, {}).get(token_or_slug)
    # Older raw slugs can open a fresh management view for the active blog.
    slug = target[0] if target is not None else token_or_slug
    return slug if slug and is_valid_slug(slug) else None


def resolve_post_action(context: ContextTypes.DEFAULT_TYPE, token: str) -> tuple[str, str] | None:
    target = context.user_data.get(K_POST_TOKENS, {}).get(token)
    if target is not None and target[1] is not None and is_valid_slug(target[0]):
        return target
    return None


def get_list_state(context: ContextTypes.DEFAULT_TYPE) -> Dict[str, Any]:
    state = context.user_data.get(K_LIST_STATE)
    if not isinstance(state, dict):
        state = {"filter": "all", "page": 1, "query": None}
        context.user_data[K_LIST_STATE] = state
    return state


def get_draft_parts(context: ContextTypes.DEFAULT_TYPE) -> List[str]:
    parts = context.user_data.get(K_BODY_PARTS)
    if not isinstance(parts, list):
        parts = []
        context.user_data[K_BODY_PARTS] = parts
    return parts


def set_draft_parts(context: ContextTypes.DEFAULT_TYPE, parts: List[str]) -> None:
    context.user_data[K_BODY_PARTS] = list(parts)


def _clear_active_draft(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Clear active in-memory and persistent draft state for a user."""
    context.user_data.pop(K_TITLE, None)
    context.user_data[K_BODY_PARTS] = []
    context.user_data.pop(K_UNDO_STACK, None)
    u = users_data[user_id]
    u.draft_title = ""
    u.draft_parts = []
    u.undo_stack = []


def _draft_title_for_save(title: str, parts: List[str]) -> str:
    title = title.strip()
    if title:
        return title
    for part in parts:
        line = (part or "").strip()
        if line:
            return line[:80]
    return "Untitled draft"


def _active_draft_data(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> Tuple[str, List[str]]:
    user = users_data[user_id]
    title = context.user_data.get(K_TITLE) or user.draft_title
    parts = get_draft_parts(context) or user.draft_parts
    return str(title or ""), parts


def _has_active_draft(title: str, parts: List[str]) -> bool:
    return bool((title or "").strip() or any((p or "").strip() for p in parts))


def _save_draft_snapshot(user_id: int, title: str, parts: List[str]) -> Optional[str]:
    if not _has_active_draft(title, parts):
        return None
    drafts = users_data[user_id].drafts
    draft_id = _new_short_id(drafts)
    display_title = _draft_title_for_save(title, parts)
    drafts[draft_id] = {
        "title": display_title,
        "parts": list(parts),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "updated_ts": time.time(),
    }
    trim_saved_drafts(drafts)
    return display_title


def _set_active_draft(
    user_id: int, context: ContextTypes.DEFAULT_TYPE, title: str, parts: List[str]
) -> None:
    context.user_data[K_TITLE] = title
    set_draft_parts(context, parts)
    context.user_data.pop(K_UNDO_STACK, None)
    u = users_data[user_id]
    u.draft_title = title
    u.draft_parts = list(parts)
    u.undo_stack = []


async def gate_callback(query: Any, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Apply cooldown gating for callback queries and answer consistently."""
    if not cooldown_ok(context):
        try:
            await query.answer(MESSAGES["PLEASE_WAIT"], show_alert=False)
        except Exception:
            pass
        return False
    try:
        await query.answer()
    except Exception:
        pass
    return True
