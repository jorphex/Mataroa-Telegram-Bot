import secrets
import time
from collections.abc import Collection
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from telegram.ext import ContextTypes

from constants import (
    CB_RETRY_PREFIX,
    K_BODY,
    K_BODY_PARTS,
    K_LIST_STATE,
    K_TITLE,
    K_UNDO_STACK,
    MESSAGES,
)
from handler_utils import cooldown_ok, is_valid_slug
from storage import UserData, save_users_data, trim_saved_drafts, users_data


async def record_retry_action(user: UserData, action_type: str, **details: Any) -> dict[str, Any]:
    previous_action = user.last_action
    action = {"type": action_type, "retry_id": secrets.token_hex(8), **details}
    user.last_action = action
    try:
        await save_users_data()
    except Exception:
        user.last_action = previous_action
        raise
    return action


def retry_callback_data(action_type: str, retry_id: str) -> str:
    return f"{CB_RETRY_PREFIX}{action_type}:{retry_id}"


def _new_short_id(existing: Collection[str]) -> str:
    # 8-char base36 token
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    while True:
        n = secrets.randbits(40)
        s = ""
        while n:
            n, r = divmod(n, 36)
            s = alphabet[r] + s
        token = s.rjust(8, "0")
        if token not in existing:
            return token


def token_for_slug(context: ContextTypes.DEFAULT_TYPE, slug: str) -> str:
    slug_to_token = context.user_data.setdefault("rev_tokens", {})
    token = slug_to_token.get(slug)
    if token is None:
        token_to_slug = context.user_data.setdefault("tokens", {})
        token = _new_short_id(token_to_slug)
        token_to_slug[token] = slug
        slug_to_token[slug] = token
    return token


def resolve_token_to_slug(context: ContextTypes.DEFAULT_TYPE, token_or_slug: str) -> Optional[str]:
    slug = context.user_data.get("tokens", {}).get(token_or_slug)
    if slug is not None:
        return slug
    # Older keyboards carry the slug directly.
    if is_valid_slug(token_or_slug):
        token_for_slug(context, token_or_slug)
        return token_or_slug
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
    context.user_data.pop(K_BODY, None)
    context.user_data[K_BODY_PARTS] = []
    context.user_data[K_UNDO_STACK] = []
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
    context.user_data[K_UNDO_STACK] = list(parts)
    u = users_data[user_id]
    u.draft_title = title
    u.draft_parts = list(parts)
    u.undo_stack = list(parts)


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
