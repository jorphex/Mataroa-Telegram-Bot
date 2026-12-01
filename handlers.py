# ruff: noqa: F401
"""Callbacks registered by the Telegram router."""

from handler_basic import cancel, enter_api_key, help_command, start
from handler_delete import (
    confirm_delete_handler,
    delete_command,
    enter_delete_slug,
    guard_delete_countdown,
    inline_delete_start,
    undo_delete_handler,
)
from handler_drafts import (
    draft_clear,
    draft_done,
    draft_preview,
    draft_save_cb,
    draft_undo_cb,
    drafts_callback,
    drafts_command,
    enter_body,
    enter_title,
    new_command,
    post,
    save_draft_command,
    template_insert_cb,
)
from handler_lists import (
    list_callback,
    list_command,
    search_command,
    toggle_publish_handler,
)
from handler_posts import (
    confirm_post_handler,
    enter_update_slug,
    enter_updated_body,
    enter_updated_title,
    inline_edit_start,
    post_publish_choice,
    toggle_slug_sync,
    update_command,
    update_publish_choice,
)
from handler_preview import rich_preview
from handler_settings import (
    error_handler,
    retry_handler,
    settings_callback,
    settings_command,
    status_command,
)
from handler_utils import close_http_client
