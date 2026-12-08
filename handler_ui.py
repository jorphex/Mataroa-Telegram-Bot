from typing import Any, List, Optional, Tuple

from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import KeyboardButtonStyle
from telegram.ext import ContextTypes

from constants import (
    CB_CANCEL,
    CB_CHOICE_DRAFT,
    CB_CHOICE_PUBLISH,
    CB_DELETE_PREFIX,
    CB_DRAFT_CLEAR,
    CB_DRAFT_DELETE_PREFIX,
    CB_DRAFT_DONE,
    CB_DRAFT_OPEN_PREFIX,
    CB_DRAFT_PREVIEW,
    CB_DRAFT_RICH_PREVIEW,
    CB_DRAFT_SAVE,
    CB_DRAFT_UNDO,
    CB_EDIT_PREFIX,
    CB_LIST_FILTER_PREFIX,
    CB_LIST_PAGE_PREFIX,
    CB_LIST_PREFIX,
    CB_LIST_REFRESH,
    CB_SLUGSYNC,
    CB_TMPL_PREFIX,
    CB_TOGGLEPUB_PREFIX,
    CB_UPDATE_CHOICE_DRAFT,
    CB_UPDATE_CHOICE_PUBLISH,
    MAX_BUTTON_TEXT,
    MAX_COPY_TEXT_CHARS,
    MAX_PREVIEW_CHARS,
    MESSAGES,
    POSTS_PAGE_SIZE,
)
from handler_state import (
    PostPreview,
    post_fingerprint,
    retry_callback_data,
    token_for_slug,
    workflow_callback_data,
)
from handler_utils import (
    is_valid_absolute_url,
    mdv2,
    safe_truncate_md,
    truncate,
)


def cancel_keyboard(context: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    """Build a Cancel inline keyboard."""
    return InlineKeyboardMarkup([[_workflow_button(context, "BUTTON_CANCEL", CB_CANCEL)]])


def retry_keyboard(action: dict[str, Any]) -> InlineKeyboardMarkup:
    callback_data = retry_callback_data(action["type"], action["retry_id"])
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(MESSAGES["BUTTON_RETRY"], callback_data=callback_data)]]
    )


def drafting_keyboard(context: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    """Build the drafting controls keyboard (done/preview/clear/undo/templates)."""
    return InlineKeyboardMarkup(
        [
            [
                _workflow_button(context, "BUTTON_DONE", CB_DRAFT_DONE),
                _workflow_button(context, "BUTTON_PREVIEW", CB_DRAFT_PREVIEW),
                _workflow_button(context, "BUTTON_DRAFT_SAVE", CB_DRAFT_SAVE),
            ],
            [
                _workflow_button(context, "BUTTON_RICH_PREVIEW", CB_DRAFT_RICH_PREVIEW),
                _workflow_button(context, "BUTTON_CLEAR", CB_DRAFT_CLEAR),
                _workflow_button(context, "BUTTON_UNDO_LAST", CB_DRAFT_UNDO),
            ],
            [
                _workflow_button(context, "BUTTON_TEMPLATE_OUTLINE", f"{CB_TMPL_PREFIX}outline"),
                _workflow_button(context, "BUTTON_TEMPLATE_NOTES", f"{CB_TMPL_PREFIX}notes"),
            ],
            [
                _workflow_button(context, "BUTTON_TEMPLATE_LINKS", f"{CB_TMPL_PREFIX}links"),
                _workflow_button(context, "BUTTON_CANCEL", CB_CANCEL),
            ],
        ]
    )


def _workflow_button(
    context: ContextTypes.DEFAULT_TYPE, message_key: str, action: str
) -> InlineKeyboardButton:
    return InlineKeyboardButton(MESSAGES[message_key], callback_data=workflow_callback_data(context, action))


def publish_choice_keyboard(
    context: ContextTypes.DEFAULT_TYPE, default_mode: Optional[str] = None, *, updating: bool = False
) -> InlineKeyboardMarkup:
    """Build keyboard to choose draft vs publish (with default marked)."""
    draft_label = MESSAGES["BUTTON_SAVE_DRAFT"]
    publish_label = MESSAGES["BUTTON_PUBLISH_NOW"]
    if default_mode == "draft":
        draft_label += " ✓"
    elif default_mode == "publish":
        publish_label += " ✓"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    draft_label,
                    callback_data=workflow_callback_data(
                        context, CB_UPDATE_CHOICE_DRAFT if updating else CB_CHOICE_DRAFT
                    ),
                ),
                InlineKeyboardButton(
                    publish_label,
                    callback_data=workflow_callback_data(
                        context, CB_UPDATE_CHOICE_PUBLISH if updating else CB_CHOICE_PUBLISH
                    ),
                    style=KeyboardButtonStyle.SUCCESS,
                ),
            ],
            [_workflow_button(context, "BUTTON_CANCEL", CB_CANCEL)],
        ]
    )


def preview_submit_keyboard(
    context: ContextTypes.DEFAULT_TYPE, preview: PostPreview, submit_callback: str, *, rich_callback: str
) -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(MESSAGES["BUTTON_SUBMIT"], callback_data=preview.callback_data(submit_callback))]
    if preview.suggested_slug:
        row.append(InlineKeyboardButton(
            MESSAGES["BUTTON_TOGGLE_SLUGSYNC"], callback_data=preview.callback_data(CB_SLUGSYNC)
        ))
    return InlineKeyboardMarkup(
        [
            row,
            [
                InlineKeyboardButton(
                    MESSAGES["BUTTON_RICH_PREVIEW"], callback_data=preview.callback_data(rich_callback)
                ),
                _workflow_button(context, "BUTTON_CANCEL", CB_CANCEL),
            ],
        ]
    )


def _escape_preview_text(text: str) -> str:
    # Escaping only adds characters, so this prefix contains any possible cutoff.
    return mdv2((text or "")[: MAX_PREVIEW_CHARS + 1])


def render_create_preview(
    title: str, body: str, published_at: Optional[str], *, markdown: bool
) -> str:
    status = "Draft" if published_at is None else "Published"
    if markdown:
        title, body = _escape_preview_text(title), _escape_preview_text(body)
        heading = "*Preview Post:*\n\n*Title:*\n"
        body_heading = "\n\n*Body:*\n"
        footer = f"\n\n*Status:*\n{status}"
    else:
        title, body = title or "", body or ""
        heading = "Preview Post:\n\nTitle:\n"
        body_heading = "\n\nBody:\n"
        footer = f"\n\nStatus:\n{status}"

    budget = MAX_PREVIEW_CHARS - len(heading) - len(body_heading) - len(footer)
    if len(title) + len(body) > budget:
        trim = safe_truncate_md if markdown else truncate
        if len(title) > max(0, budget):
            title = trim(title, budget)
        body = trim(body, budget - len(title))
    return f"{heading}{title}{body_heading}{body}{footer}"


def render_update_preview(
    title: str,
    body: str,
    published_at: Optional[str],
    current_slug: str,
    suggested: str,
    slug_sync: bool,
    *,
    markdown: bool,
) -> str:
    status = "Draft" if published_at is None else "Published"
    sync_state = "sync ON" if slug_sync else "sync OFF"
    if markdown:
        title, body = _escape_preview_text(title), _escape_preview_text(body)
        slug_line = _escape_preview_text(current_slug)
        if current_slug != suggested:
            slug_line += f" → {_escape_preview_text(suggested)}"
        heading = "*Preview Updated Post:*\n\n*Title:*\n"
        body_heading = "\n\n*Body:*\n"
        slug_heading = "\n\n*Slug:*\n"
        footer = f" \\({sync_state}\\)\n\n*Status:*\n{status}"
    else:
        title, body = title or "", body or ""
        slug_line = (current_slug or "") if current_slug == suggested else f"{current_slug} -> {suggested}"
        heading = "Preview Updated Post:\n\nTitle:\n"
        body_heading = "\n\nBody:\n"
        slug_heading = "\n\nSlug:\n"
        footer = f" ({sync_state})\n\nStatus:\n{status}"

    budget = (MAX_PREVIEW_CHARS - len(heading) - len(body_heading) - len(slug_heading) - len(footer))
    excess = len(body) + len(title) + len(slug_line) - budget
    if excess > 0:
        trim = safe_truncate_md if markdown else truncate
        # Keep slug information ahead of title and body when space runs out.
        parts = [body, title, slug_line]
        for index, part in enumerate(parts):
            trimmed = trim(part, len(part) - excess)
            parts[index] = trimmed
            excess -= len(part) - len(trimmed)
            if excess <= 0:
                break
        body, title, slug_line = parts
    return f"{heading}{title}{body_heading}{body}{slug_heading}{slug_line}{footer}"


def _post_action_row(token: str) -> List[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(MESSAGES["BUTTON_EDIT"], callback_data=f"{CB_EDIT_PREFIX}{token}"),
        InlineKeyboardButton(MESSAGES["BUTTON_DELETE"], callback_data=f"{CB_DELETE_PREFIX}{token}"),
    ]


def post_result_keyboard(
    slug: Optional[str], url: Optional[str], context: ContextTypes.DEFAULT_TYPE, *, published: bool
) -> Optional[InlineKeyboardMarkup]:
    rows = []
    if slug:
        token = token_for_slug(context, slug)
        rows.append([InlineKeyboardButton(MESSAGES["BUTTON_MANAGE"], callback_data=f"{CB_LIST_PREFIX}manage:{token}")])
    if url and is_valid_absolute_url(url):
        links = [InlineKeyboardButton(MESSAGES["BUTTON_OPEN"], url=url)]
        if published and len(url) <= MAX_COPY_TEXT_CHARS:
            links.append(InlineKeyboardButton(MESSAGES["BUTTON_COPY_LINK"], copy_text=CopyTextButton(url)))
        rows.append(links)
    return InlineKeyboardMarkup(rows) if rows else None


def list_nav_keyboard(
    filter_mode: str, page: int, total_pages: int
) -> List[List[InlineKeyboardButton]]:
    """Build navigation and filter controls for the posts list view."""
    btns = []
    # Filters
    btns.append(
        [
            InlineKeyboardButton(
                f"{MESSAGES['FILTER_ALL']}{' ✓' if filter_mode=='all' else ''}", callback_data=f"{CB_LIST_FILTER_PREFIX}all"
            ),
            InlineKeyboardButton(
                f"{MESSAGES['FILTER_PUBLISHED']}{' ✓' if filter_mode=='published' else ''}",
                callback_data=f"{CB_LIST_FILTER_PREFIX}published",
            ),
            InlineKeyboardButton(
                f"{MESSAGES['FILTER_DRAFTS']}{' ✓' if filter_mode=='drafts' else ''}", callback_data=f"{CB_LIST_FILTER_PREFIX}drafts"
            ),
        ]
    )
    # Paging
    nav = []
    if page > 1:
        prev_label = f"{MESSAGES['BUTTON_PREV']} ({page}/{total_pages})"
        nav.append(InlineKeyboardButton(prev_label, callback_data=f"{CB_LIST_PAGE_PREFIX}prev"))
    if page < total_pages:
        next_label = f"{MESSAGES['BUTTON_NEXT']} ({page}/{total_pages})"
        nav.append(InlineKeyboardButton(next_label, callback_data=f"{CB_LIST_PAGE_PREFIX}next"))
    if nav:
        btns.append(nav)
    # Refresh
    btns.append([InlineKeyboardButton(MESSAGES["BUTTON_REFRESH"], callback_data=CB_LIST_REFRESH)])
    return btns


def build_list_message(
    posts: List[dict],
    filter_mode: str,
    page: int,
    query: Optional[str],
    preview_length: int,
    context: ContextTypes.DEFAULT_TYPE,
) -> Tuple[str, InlineKeyboardMarkup, int]:
    """Build list text (MarkdownV2) and keyboard; returns (message, keyboard, page_used)."""
    # Filter
    filtered = posts
    if filter_mode == "published":
        filtered = [p for p in posts if p.get("published_at")]
    elif filter_mode == "drafts":
        filtered = [p for p in posts if not p.get("published_at")]
    if query:
        q = query.lower()
        filtered = [
            p
            for p in filtered
            if q in (p.get("title") or "").lower() or q in (p.get("body") or "").lower()
        ]

    total = len(filtered)
    total_pages = max(1, (total + POSTS_PAGE_SIZE - 1) // POSTS_PAGE_SIZE)
    page_clamped = max(1, min(page, total_pages))
    start = (page_clamped - 1) * POSTS_PAGE_SIZE
    page_posts = filtered[start : start + POSTS_PAGE_SIZE]

    header = mdv2(MESSAGES["LIST_HEADER"].format(total=total))
    lines: List[str] = [header, mdv2(f"Page {page_clamped}/{total_pages}")]
    rows: List[List[InlineKeyboardButton]] = []
    for p in page_posts:
        title = p.get("title", "No Title")
        slug = p.get("slug", "")
        is_pub = bool(p.get("published_at"))
        status = "🟢" if is_pub else "📝"
        preview_raw = truncate(p.get("body", ""), preview_length)
        title_md = mdv2(title)
        slug_md = mdv2(slug)
        preview_md = mdv2(preview_raw)
        lines.append(f"\n{status} *{title_md}*\n{slug_md}\n{preview_md}")
        label = truncate(f"Manage • {title}", MAX_BUTTON_TEXT)
        token = token_for_slug(context, slug) if slug else ""
        rows.append([InlineKeyboardButton(label, callback_data=f"{CB_LIST_PREFIX}manage:{token}")])
    if not page_posts:
        lines.append(f"\n{mdv2(MESSAGES['LIST_NO_MATCH'])}")

    rows += list_nav_keyboard(filter_mode, page_clamped, total_pages)

    return "\n".join(lines), InlineKeyboardMarkup(rows), page_clamped


def build_manage_post_view(
    post: dict,
    slug: str,
    context: ContextTypes.DEFAULT_TYPE,
) -> Tuple[str, InlineKeyboardMarkup]:
    """Build the manage-post message and controls for a single post."""
    title = post.get("title", "No Title")
    url = post.get("url", "")
    is_pub = bool(post.get("published_at"))
    status = "Published" if is_pub else "Draft"
    text = (
        f"*🛠 Manage Post*\n\n"
        f"*Title:*\n{mdv2(title)}\n\n"
        f"*Slug:*\n{mdv2(slug)}\n\n"
        f"*Status:*\n{mdv2(status)}"
    )
    rows = []
    actions = []
    fingerprint = post_fingerprint(post)
    if fingerprint is not None:
        token = token_for_slug(context, slug, fingerprint=fingerprint)
        rows.append(_post_action_row(token))
        mode = "unpublish" if is_pub else "publish"
        label = MESSAGES["BUTTON_UNPUBLISH"] if is_pub else MESSAGES["BUTTON_PUBLISH"]
        actions.append(InlineKeyboardButton(label, callback_data=f"{CB_TOGGLEPUB_PREFIX}{mode}:{token}"))
    if is_valid_absolute_url(url):
        actions.append(InlineKeyboardButton(MESSAGES["BUTTON_OPEN"], url=url))
    if actions:
        rows.append(actions)
    rows.append(
        [
            InlineKeyboardButton(MESSAGES["BUTTON_COPY_SLUG"], copy_text=CopyTextButton(slug)),
            InlineKeyboardButton(
                MESSAGES["BUTTON_BACK_TO_LIST"], callback_data=f"{CB_LIST_PREFIX}back"
            )
        ]
    )
    return text, InlineKeyboardMarkup(rows)


def build_drafts_message(drafts: dict[str, dict[str, Any]]) -> Tuple[str, InlineKeyboardMarkup]:
    if not drafts:
        return MESSAGES["DRAFTS_EMPTY"], InlineKeyboardMarkup([])
    ordered = sorted(drafts.items(), key=lambda item: item[1].get("updated_ts", 0.0), reverse=True)
    lines = [MESSAGES["DRAFTS_HEADER"].format(count=len(ordered))]
    rows: List[List[InlineKeyboardButton]] = []
    for idx, (did, dval) in enumerate(ordered, start=1):
        title = dval.get("title", "Untitled draft")
        updated = dval.get("updated_at", "")
        lines.append(f"{idx}. {title} ({updated})" if updated else f"{idx}. {title}")
        open_label = truncate(f"{MESSAGES['BUTTON_DRAFT_OPEN']} • {title}", MAX_BUTTON_TEXT)
        rows.append(
            [
                InlineKeyboardButton(open_label, callback_data=f"{CB_DRAFT_OPEN_PREFIX}{did}"),
                InlineKeyboardButton(
                    MESSAGES["BUTTON_DRAFT_DELETE"],
                    callback_data=f"{CB_DRAFT_DELETE_PREFIX}{did}",
                ),
            ]
        )
    return "\n".join(lines), InlineKeyboardMarkup(rows)
