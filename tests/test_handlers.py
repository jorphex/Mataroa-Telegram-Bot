from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram.error import BadRequest
from telegram.ext import Application, CallbackContext

import handler_delete
import handler_drafts
import handler_lists
import handler_posts
import handler_settings
import handler_state
import handlers as h
import storage
from constants import (
    CB_DELETE_PREFIX,
    CB_EDIT_PREFIX,
    CB_LIST_REFRESH,
    CB_TOGGLEPUB_PREFIX,
    ENTER_BODY,
    ENTER_PUBLISH_CHOICE_UPDATE,
    ENTER_TITLE,
    K_BODY,
    K_BODY_PARTS,
    K_POSTS_CACHE,
    K_TITLE,
    K_UNDO_STACK,
    MESSAGES,
)
from handler_ui import build_manage_post_view
from handler_utils import allowed_user_ids, extract_message_text
from storage import UserData, users_data


class FakeMessage:
    def __init__(self, text, user_id=1):
        self.text = text
        self.from_user = SimpleNamespace(id=user_id)
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))
        return SimpleNamespace(chat_id=10, message_id=20)


class FakeQuery:
    def __init__(self, user_id=1, data=None):
        self.from_user = SimpleNamespace(id=user_id)
        self.data = data
        self.message = SimpleNamespace(chat_id=10, message_id=20)
        self.edits = []

    async def answer(self, *args, **kwargs):
        pass

    async def edit_message_text(self, text, **kwargs):
        self.edits.append((text, kwargs))

    def as_update(self):
        return SimpleNamespace(
            callback_query=self,
            effective_user=self.from_user,
            effective_chat=SimpleNamespace(id=self.message.chat_id, type="private"),
        )


class FakeContext:
    def __init__(self):
        self.user_data = {}
        self.application = SimpleNamespace(user_data={})


class FakeBot:
    def __init__(self, *, fail_edit=False):
        self.fail_edit = fail_edit
        self.edits = []
        self.sends = []

    async def edit_message_text(self, **kwargs):
        if self.fail_edit:
            raise RuntimeError("edit failed")
        self.edits.append(kwargs)

    async def send_message(self, chat_id, **kwargs):
        self.sends.append((chat_id, kwargs))


class MarkdownRaisesMessage:
    text = "plain fallback"
    entities = [object()]

    @property
    def text_markdown(self):
        raise ValueError("unsupported entity")

    @property
    def text_markdown_v2(self):
        raise ValueError("unsupported entity")


@pytest.fixture(autouse=True)
def clear_allowlist_cache():
    allowed_user_ids.cache_clear()
    yield
    allowed_user_ids.cache_clear()


def test_extract_message_text_falls_back_when_markdown_rendering_fails():
    assert extract_message_text(MarkdownRaisesMessage()) == "plain fallback"


def test_allowed_user_ids_ignores_bad_entries_and_caches(monkeypatch):
    monkeypatch.setenv("MATAROA_BOT_ALLOWED_USERS", "1,bad, 2")

    assert allowed_user_ids() == {1, 2}

    monkeypatch.setenv("MATAROA_BOT_ALLOWED_USERS", "3")
    assert allowed_user_ids() == {1, 2}


def test_build_manage_post_view_uses_tokenized_actions():
    users_data[1] = UserData(api_key="key")
    context = FakeContext()
    post = {
        "title": "Title *x*",
        "published_at": "2026-06-09",
        "url": "https://example.com/post",
    }

    text, markup = build_manage_post_view(post, "my-post", context)

    rows = markup.inline_keyboard
    assert "Manage Post" in text
    assert "Published" in text
    assert rows[0][0].callback_data.startswith(CB_EDIT_PREFIX)
    assert rows[0][1].callback_data.startswith(CB_DELETE_PREFIX)
    assert rows[1][0].callback_data.startswith(CB_TOGGLEPUB_PREFIX)
    assert rows[1][1].url == "https://example.com/post"


@pytest.mark.asyncio
async def test_enter_body_preserves_user_whitespace(monkeypatch):
    async def save_noop(context):
        return None

    monkeypatch.setattr(handler_drafts, "schedule_users_data_save", save_noop)
    users_data[1] = UserData(api_key="key", draft_title="Title")
    context = FakeContext()
    update = SimpleNamespace(message=FakeMessage("  indented\n\n", user_id=1))

    result = await h.enter_body(update, context)

    assert result == ENTER_BODY
    assert context.user_data[K_BODY_PARTS] == ["  indented\n\n"]
    assert users_data[1].draft_parts == ["  indented\n\n"]


@pytest.mark.asyncio
async def test_enter_updated_body_preserves_user_whitespace():
    users_data[1] = UserData(api_key="key")
    context = FakeContext()
    update = SimpleNamespace(message=FakeMessage("\n# Heading\n", user_id=1))

    result = await h.enter_updated_body(update, context)

    assert result == ENTER_PUBLISH_CHOICE_UPDATE
    assert context.user_data[K_BODY] == "\n# Heading\n"


@pytest.mark.asyncio
async def test_draft_clear_clears_title_body_and_persistent_resume(monkeypatch):
    async def save_noop(context):
        return None

    monkeypatch.setattr(handler_drafts, "schedule_users_data_save", save_noop)
    users_data[1] = UserData(
        api_key="key",
        draft_title="Stale title",
        draft_parts=["body"],
        undo_stack=["body"],
    )
    context = FakeContext()
    context.user_data.update(
        {K_TITLE: "Stale title", K_BODY_PARTS: ["body"], K_UNDO_STACK: ["body"]}
    )
    update = SimpleNamespace(message=FakeMessage("/clear", user_id=1), callback_query=None)

    result = await h.draft_clear(update, context)

    assert result == ENTER_TITLE
    assert K_TITLE not in context.user_data
    assert context.user_data[K_BODY_PARTS] == []
    assert users_data[1].draft_title == ""
    assert users_data[1].draft_parts == []
    assert "Enter the title" in update.message.replies[-1][0]


@pytest.mark.asyncio
async def test_submit_create_success_clears_context_and_persistent_draft(monkeypatch):
    async def save_noop():
        return None

    async def api_call_noop(*args, **kwargs):
        return httpx.Response(200), {
            "ok": True,
            "slug": "new-post",
            "url": "https://example.com/blog/new-post/",
        }

    monkeypatch.setattr(handler_posts, "save_users_data", save_noop)
    monkeypatch.setattr(handler_posts, "api_call", api_call_noop)
    users_data[1] = UserData(
        api_key="key",
        draft_title="Title",
        draft_parts=["body"],
        undo_stack=["body"],
        last_action={"type": "create"},
    )
    context = FakeContext()
    context.user_data.update(
        {
            K_TITLE: "Title",
            K_BODY: "body",
            K_BODY_PARTS: ["body"],
            K_UNDO_STACK: ["body"],
        }
    )
    query = FakeQuery(user_id=1)

    await handler_posts._submit_create_post(query, context)

    assert K_TITLE not in context.user_data
    assert K_BODY not in context.user_data
    assert context.user_data[K_BODY_PARTS] == []
    assert users_data[1].draft_title == ""
    assert users_data[1].draft_parts == []
    assert users_data[1].last_action == {}


@pytest.mark.asyncio
async def test_notify_delete_result_falls_back_to_send_when_edit_fails():
    bot = FakeBot(fail_edit=True)
    context = SimpleNamespace(application=SimpleNamespace(bot=bot))

    await handler_delete.notify_delete_result(context, 10, 20, "done")

    assert bot.edits == []
    assert bot.sends == [(10, {"text": "done", "reply_markup": None})]


@pytest.mark.asyncio
async def test_list_refresh_fetches_once_on_cache_miss(monkeypatch):
    users_data[1] = UserData(api_key="key")
    api_call = AsyncMock(return_value=(httpx.Response(200), {"post_list": []}))
    monkeypatch.setattr(handler_lists, "api_call", api_call)
    query = FakeQuery(data=CB_LIST_REFRESH)

    await handler_lists.list_callback(query.as_update(), FakeContext())

    api_call.assert_awaited_once()
    assert query.edits[-1][1]["parse_mode"] == "MarkdownV2"


@pytest.mark.asyncio
async def test_stale_retry_button_does_not_run_a_different_action(monkeypatch):
    last_action = {"type": "delete", "slug": "old-post", "retry_id": "same-id"}
    users_data[1] = UserData(api_key="key", last_action=last_action)
    schedule_delete = AsyncMock()
    monkeypatch.setattr(handler_settings, "schedule_delete_with_undo", schedule_delete)
    query = FakeQuery(data="retry:create:same-id")

    await handler_settings.retry_handler(query.as_update(), FakeContext())

    schedule_delete.assert_not_awaited()
    assert query.edits[-1][0] == MESSAGES["INVALID_OR_STALE_ACTION"]
    assert users_data[1].last_action == last_action


@pytest.mark.asyncio
@pytest.mark.parametrize("callback_data", ["retry:delete", "retry:delete:old-attempt"])
async def test_stale_delete_retry_does_not_schedule_the_current_action(monkeypatch, callback_data):
    last_action = {"type": "delete", "slug": "another-post", "retry_id": "current-attempt"}
    users_data[1] = UserData(api_key="key", last_action=last_action)
    schedule_delete = AsyncMock()
    monkeypatch.setattr(handler_settings, "schedule_delete_with_undo", schedule_delete)
    query = FakeQuery(data=callback_data)

    await handler_settings.retry_handler(query.as_update(), FakeContext())

    schedule_delete.assert_not_awaited()
    assert query.edits[-1][0] == MESSAGES["INVALID_OR_STALE_ACTION"]
    assert users_data[1].last_action == last_action


@pytest.mark.asyncio
async def test_delete_is_not_scheduled_if_telegram_does_not_show_undo(monkeypatch):
    last_action = {"type": "delete", "slug": "post", "retry_id": "last-attempt"}
    users_data[1] = UserData(api_key="key", last_action=last_action)
    save = AsyncMock()
    monkeypatch.setattr(handler_state, "save_users_data", save)
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    query = FakeQuery(data="retry:delete:last-attempt")

    async def telegram_rejects_edit(*args, **kwargs):
        assert app.job_queue.jobs() == ()
        raise BadRequest("Message to edit not found")

    query.edit_message_text = telegram_rejects_edit
    with pytest.raises(BadRequest):
        await handler_settings.retry_handler(query.as_update(), context)

    assert app.job_queue.jobs() == ()
    assert users_data[1].last_action == last_action
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_storage_failure_cancels_delete_after_undo_is_displayed(monkeypatch):
    last_action = {"type": "delete", "slug": "previous-post", "retry_id": "last-attempt"}
    users_data[1] = UserData(api_key="key", last_action=last_action)
    monkeypatch.setattr(handler_state, "save_users_data", AsyncMock(side_effect=OSError("disk full")))
    notify = AsyncMock()
    monkeypatch.setattr(handler_delete, "notify_delete_result", notify)
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    query = FakeQuery()

    with pytest.raises(OSError, match="disk full"):
        await handler_delete.schedule_delete_with_undo(query.as_update(), context, "post")

    assert query.edits[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data.startswith("undodel:")
    assert app.job_queue.jobs() == ()
    assert users_data[1].last_action == last_action
    notify.assert_awaited_once_with(context, 10, 20, MESSAGES["FAILED_DELETE_POST_FMT"].format(slug="post"))


@pytest.mark.asyncio
async def test_delete_retry_survives_restart_and_can_only_be_used_once(monkeypatch):
    users_data[1] = UserData(api_key="key")
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    api = AsyncMock(return_value=(httpx.Response(403), None))
    notify = AsyncMock()
    monkeypatch.setattr(handler_delete, "api_call", api)
    monkeypatch.setattr(handler_delete, "notify_delete_result", notify)
    query = FakeQuery()
    await handler_delete.schedule_delete_with_undo(query.as_update(), context, "post")
    (failed_job,) = app.job_queue.jobs()
    failed_job.schedule_removal()
    await handler_delete.execute_delete_job(CallbackContext.from_job(failed_job, app))
    keyboard = notify.await_args.kwargs["reply_markup"]
    retry_button = keyboard.inline_keyboard[0][0].callback_data
    retry_id = users_data[1].last_action["retry_id"]
    assert retry_button == f"retry:delete:{retry_id}"

    await storage.load_users_data()
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    retry = FakeQuery(data=retry_button)
    await handler_settings.retry_handler(retry.as_update(), context)

    (retry_job,) = app.job_queue.jobs()
    assert retry_job.data["slug"] == "post"
    assert retry_job.data["retry_id"] != retry_id
    context.user_data.pop("last_tap")
    duplicate = FakeQuery(data=retry_button)
    await handler_settings.retry_handler(duplicate.as_update(), context)
    assert app.job_queue.jobs() == (retry_job,)
    assert duplicate.edits[-1][0] == MESSAGES["INVALID_OR_STALE_ACTION"]
    api.assert_awaited_once()


@pytest.mark.asyncio
async def test_save_draft_converts_numeric_title_from_legacy_retry_state(monkeypatch):
    users_data[1] = UserData(api_key="key", draft_parts=["body"])
    context = FakeContext()
    context.user_data[K_TITLE] = 17
    monkeypatch.setattr(handler_drafts, "schedule_users_data_save", AsyncMock())
    message = FakeMessage("/save")
    update = SimpleNamespace(
        message=message,
        callback_query=None,
        effective_user=message.from_user,
        effective_chat=SimpleNamespace(id=10, type="private"),
    )

    await handler_drafts.save_draft_command(update, context)

    assert message.replies[-1][0] == MESSAGES["DRAFT_SAVED_AS"].format(title="17")
    assert next(iter(users_data[1].drafts.values()))["title"] == "17"


@pytest.mark.asyncio
async def test_publish_toggle_retry_reuses_payload_and_refreshes_list(monkeypatch):
    users_data[1] = UserData(api_key="key")
    api_call = AsyncMock(side_effect=[
        (httpx.Response(200), {"slug": "old-post", "published_at": "2026-06-09"}),
        (httpx.Response(400), None),
        (httpx.Response(204), None),
        (httpx.Response(200), []),
    ])
    monkeypatch.setattr(handler_lists, "api_call", api_call)
    context = FakeContext()
    toggle = FakeQuery(data=f"{CB_TOGGLEPUB_PREFIX}old-post")

    await handler_lists.toggle_publish_handler(toggle.as_update(), context)

    retry = toggle.edits[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data
    assert retry == f"retry:togglepub:{users_data[1].last_action['retry_id']}"
    assert users_data[1].last_action["payload"] == {"published_at": None}
    context.user_data.pop("last_tap")
    query = FakeQuery(data=retry)
    await handler_settings.retry_handler(query.as_update(), context)

    assert [call.args[0] for call in api_call.await_args_list] == ["GET", "PATCH", "PATCH", "GET"]
    assert api_call.await_args_list[1] == api_call.await_args_list[2]
    assert context.user_data[K_POSTS_CACHE]["posts"] == []
    assert users_data[1].last_action == {}
    assert query.edits[-1][1]["parse_mode"] == "MarkdownV2"


@pytest.mark.asyncio
async def test_delete_jobs_share_user_context_and_ignore_replaced_or_undone_jobs(monkeypatch):
    user = UserData(api_key="key")
    user.settings["confirm_before_delete"] = False
    users_data[1] = user
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    message = FakeMessage("/delete old-post")
    update = SimpleNamespace(
        callback_query=None,
        message=message,
        effective_user=message.from_user,
        effective_chat=SimpleNamespace(id=10, type="private"),
    )
    api_call = AsyncMock(return_value=(httpx.Response(204), None))
    notify = AsyncMock()
    monkeypatch.setattr(handler_delete, "api_call", api_call)
    monkeypatch.setattr(handler_delete, "notify_delete_result", notify)
    context.args = ["old-post"]

    await handler_delete.delete_command(update, context)
    (original,) = app.job_queue.jobs()
    assert original.user_id == 1
    assert (original.data["chat_id"], original.data["message_id"]) == (10, 20)
    undo_button = message.replies[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data

    inline = FakeQuery(data=f"{CB_DELETE_PREFIX}old-post")
    await handler_delete.inline_delete_start(inline.as_update(), context)
    (replacement,) = app.job_queue.jobs()
    assert replacement is not original
    await handler_delete.execute_delete_job(CallbackContext.from_job(original, app))
    api_call.assert_not_awaited()

    context.user_data.pop("last_tap")
    undo = FakeQuery(data=undo_button)
    await handler_delete.undo_delete_handler(undo.as_update(), context)
    assert undo.edits[-1][0] == MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="old-post")
    assert not app.job_queue.jobs()
    await handler_delete.execute_delete_job(CallbackContext.from_job(replacement, app))
    api_call.assert_not_awaited()

    await handler_delete.delete_command(update, context)
    (final_job,) = app.job_queue.jobs()
    context.user_data[K_POSTS_CACHE] = {"posts": []}
    await handler_delete.execute_delete_job(CallbackContext.from_job(final_job, app))
    api_call.assert_awaited_once_with("DELETE", "key", slug="old-post")
    notify.assert_awaited_once()
    assert notify.await_args.args[1:] == (10, 20, MESSAGES["POST_DELETED"].format(slug="old-post"))
    assert K_POSTS_CACHE not in context.user_data
    assert user.last_action == {}
