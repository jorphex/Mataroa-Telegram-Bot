import asyncio
from html import escape

from markdown_it import MarkdownIt
from telegram import LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, EndPointNotFound
from telegram.ext import ContextTypes

from constants import (
    CB_DRAFT_RICH_PREVIEW,
    CB_POST_RICH_PREVIEW,
    CB_UPDATE_RICH_PREVIEW,
    K_TITLE,
    MAX_RICH_PREVIEW_CHARS,
)
from handler_posts import matching_update_preview
from handler_state import gate_callback, get_draft_parts, matching_post_preview
from handler_ui import render_create_preview, render_update_preview
from handler_utils import ensure_allowed, ensure_private

# Raw HTML could contain Telegram's interactive <tg-button> markup.
markdown_renderer = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


async def rich_preview(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return
    if not await ensure_private(update, context):
        return

    preview = None
    is_update = query.data.startswith(CB_UPDATE_RICH_PREVIEW)
    if query.data.startswith(f"{CB_DRAFT_RICH_PREVIEW}:"):
        title = context.user_data.get(K_TITLE) or "(no title)"
        if not await gate_callback(query, context):
            return
        body = "\n".join(get_draft_parts(context))
        published_at = None
    else:
        if is_update:
            preview = await matching_update_preview(query, context, CB_UPDATE_RICH_PREVIEW)
        else:
            preview = await matching_post_preview(query, context, CB_POST_RICH_PREVIEW)
        if preview is None or not await gate_callback(query, context):
            return
        title, body, published_at = preview.title, preview.body, preview.published_at
    status = "Published" if published_at is not None else "Draft"
    heading = "Updated post preview" if is_update else "Post preview"
    metadata = f"<h1>{heading}</h1><p><b>Title:</b> {escape(title)}</p><p><b>Status:</b> {status}</p>"
    if preview and preview.slug:
        slug = f"{preview.slug} → {preview.suggested_slug}" if preview.slug_sync else preview.slug
        metadata += f"<p><b>Slug:</b> {escape(slug)}</p>"

    chat_id = update.effective_chat.id
    thread_id = getattr(query.message, "message_thread_id", None)
    if len(metadata) + len(body) <= MAX_RICH_PREVIEW_CHARS:
        rendered = await asyncio.to_thread(markdown_renderer.render, body)
        # Telegram represents tables as rows directly under the table.
        for tag in ("thead", "tbody"):
            rendered = rendered.replace(f"<{tag}>\n", "").replace(f"</{tag}>\n", "")
        rendered = rendered.replace('style="text-align:', 'align="')
        try:
            await context.bot.do_api_request(
                "send_rich_message",
                api_kwargs={
                    "chat_id": chat_id,
                    "message_thread_id": thread_id,
                    "rich_message": {"html": metadata + rendered, "skip_entity_detection": True},
                },
            )
        except (BadRequest, EndPointNotFound):
            pass
        else:
            return

    # Reuse the capped text preview when the rich request is definitively rejected.
    if preview and preview.slug:
        text = render_update_preview(
            title, body, published_at, preview.slug, preview.suggested_slug or preview.slug,
            preview.slug_sync, markdown=True,
        )
    else:
        text = render_create_preview(title, body, published_at, markdown=True)
    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode=ParseMode.MARKDOWN_V2,
        message_thread_id=thread_id,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
