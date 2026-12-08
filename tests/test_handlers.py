import asyncio
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import httpx
import pytest
from telegram.error import BadRequest, NetworkError
from telegram.ext import Application, CallbackContext

import handler_delete
import handler_drafts
import handler_lists
import handler_posts
import handler_settings
import handler_state
import handler_utils
import storage
from constants import (
    CB_CHOICE_PUBLISH,
    CB_DELETE_PREFIX,
    CB_EDIT_PREFIX,
    CB_LIST_REFRESH,
    CB_SUBMIT_POST,
    CB_SUBMIT_UPDATE,
    CB_TOGGLEPUB_PREFIX,
    CB_UPDATE_CHOICE_PUBLISH,
    ENTER_BODY,
    ENTER_PUBLISH_CHOICE_UPDATE,
    ENTER_TITLE,
    K_BODY_PARTS,
    K_POST_PREVIEW,
    K_POSTS_CACHE,
    K_TITLE,
    K_UNDO_STACK,
    K_UPDATE_EDIT,
    MESSAGES,
)
from handler_ui import (
    build_manage_post_view,
    post_result_keyboard,
    publish_choice_keyboard,
)
from handler_utils import allowed_user_ids, extract_message_text
from storage import UserData, users_data

POST_TARGET = handler_delete.DeleteTarget("key", "post", "a" * 64)


class FakeMessage:
    def __init__(self, text, user_id=1):
        self.text = text
        self.from_user = SimpleNamespace(id=user_id)
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))
        async def edit_text(new_text, **new_kwargs):
            self.replies.append((new_text, new_kwargs))

        return SimpleNamespace(chat_id=10, message_id=20, edit_text=edit_text)


class FakeQuery:
    def __init__(self, user_id=1, data=None):
        self.from_user = SimpleNamespace(id=user_id)
        self.data = data
        self.message = SimpleNamespace(chat_id=10, message_id=20)
        self.edits = []
        self.answers = []

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))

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
        handler_state.begin_workflow(self, "key")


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
        "body": "Body",
        "published_at": "2026-06-09",
        "url": "https://example.com/post",
    }

    text, markup = build_manage_post_view(post, "my-post", context)

    rows = markup.inline_keyboard
    assert "Manage Post" in text
    assert "Published" in text
    assert rows[0][0].callback_data.startswith(CB_EDIT_PREFIX)
    assert rows[0][1].callback_data.startswith(CB_DELETE_PREFIX)
    assert rows[1][0].callback_data.startswith(f"{CB_TOGGLEPUB_PREFIX}unpublish:")
    assert rows[1][1].url == "https://example.com/post"
    assert rows[2][0].copy_text.text == "my-post"


@pytest.mark.parametrize(
    ("published", "path_length", "can_copy"),
    [(True, 12, True), (False, 12, False), (True, 300, False)],
)
def test_copy_link_only_for_publish_results_with_copyable_urls(published, path_length, can_copy):
    url = "https://example.com/" + "x" * path_length
    keyboard = post_result_keyboard("test", url, FakeContext(), published=published)
    links = keyboard.inline_keyboard[-1]
    assert links[0].url == url
    assert any(button.copy_text for button in links) == can_copy
    if can_copy:
        assert links[1].copy_text.text == url


def test_publish_buttons_are_scoped_to_the_workflow():
    context = FakeContext()
    button = publish_choice_keyboard(context).inline_keyboard[0][1]
    assert button.callback_data == handler_state.workflow_callback_data(context, CB_CHOICE_PUBLISH)
    assert button.to_dict()["style"] == "success"
    update_button = publish_choice_keyboard(context, updating=True).inline_keyboard[0][1]
    assert update_button.callback_data == handler_state.workflow_callback_data(context, CB_UPDATE_CHOICE_PUBLISH)


@pytest.mark.asyncio
async def test_enter_body_preserves_user_whitespace(monkeypatch):
    async def save_noop(context):
        return None

    monkeypatch.setattr(handler_drafts, "schedule_users_data_save", save_noop)
    users_data[1] = UserData(api_key="key", draft_title="Title")
    context = FakeContext()
    update = SimpleNamespace(message=FakeMessage("  indented\n\n", user_id=1))

    result = await handler_drafts.enter_body(update, context)

    assert result == ENTER_BODY
    assert context.user_data[K_BODY_PARTS] == ["  indented\n\n"]
    assert users_data[1].draft_parts == ["  indented\n\n"]


@pytest.mark.asyncio
async def test_enter_updated_body_preserves_user_whitespace():
    users_data[1] = UserData(api_key="key")
    context = FakeContext()
    context.user_data[K_UPDATE_EDIT] = handler_posts.PostEdit("key", "post", POST_TARGET.fingerprint)
    update = SimpleNamespace(message=FakeMessage("\n# Heading\n", user_id=1))

    result = await handler_posts.enter_updated_body(update, context)

    assert result == ENTER_PUBLISH_CHOICE_UPDATE
    assert context.user_data[K_UPDATE_EDIT].body == "\n# Heading\n"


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

    result = await handler_drafts.draft_clear(update, context)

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
            K_BODY_PARTS: ["body"],
            K_UNDO_STACK: ["body"],
        }
    )
    query = FakeQuery(user_id=1)

    await handler_posts._submit_create_post(
        query, context, {"title": "Title", "body": "body", "published_at": None}
    )

    assert K_TITLE not in context.user_data
    assert context.user_data[K_BODY_PARTS] == []
    assert users_data[1].draft_title == ""
    assert users_data[1].draft_parts == []
    assert users_data[1].last_action == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("updating", [False, True])
async def test_submit_survives_a_pre_request_save_failure(monkeypatch, updating):
    users_data[1] = UserData(api_key="key")
    context = FakeContext()
    context.bot = SimpleNamespace(send_message=AsyncMock())
    post = {"slug": "post", "title": "Current title", "body": "Current body", "published_at": None}
    preview = handler_state.PostPreview(
        "key", "Title", "body", None, slug="post" if updating else None,
        fingerprint=handler_state.post_fingerprint(post) if updating else None,
    )
    context.user_data[K_POST_PREVIEW] = preview
    query = FakeQuery(data=preview.callback_data(CB_SUBMIT_UPDATE if updating else CB_SUBMIT_POST))
    save = AsyncMock(side_effect=[OSError("disk full"), None])
    responses = [(httpx.Response(204), None)]
    if updating:
        responses[:0] = [(httpx.Response(200), post)] * 3
    api = AsyncMock(side_effect=responses)
    monkeypatch.setattr(handler_state, "save_users_data", save)
    monkeypatch.setattr(handler_posts, "api_call", api)
    monkeypatch.setattr(handler_state, "api_call", api)

    await handler_posts.confirm_post_handler(query.as_update(), context)
    assert context.user_data[K_POST_PREVIEW] is preview
    context.bot.send_message.assert_awaited_once_with(10, MESSAGES["POST_ATTEMPT_SAVE_FAILED"])
    assert [call.args[0] for call in api.await_args_list] == (["GET"] if updating else [])

    context.user_data.pop("last_tap")
    await handler_posts.confirm_post_handler(query.as_update(), context)
    assert [call.args[0] for call in api.await_args_list] == (["GET", "GET", "GET", "PATCH"] if updating else ["POST"])
    assert K_POST_PREVIEW not in context.user_data


@pytest.mark.asyncio
async def test_submit_stays_consumed_if_storage_fails_after_a_create(monkeypatch):
    users_data[1] = UserData(api_key="key")
    context = FakeContext()
    preview = handler_state.PostPreview("key", "Title", "body", None)
    context.user_data[K_POST_PREVIEW] = preview
    query = FakeQuery(data=preview.callback_data(CB_SUBMIT_POST))
    api = AsyncMock(return_value=(httpx.Response(204), None))
    monkeypatch.setattr(handler_posts, "api_call", api)
    monkeypatch.setattr(handler_posts, "save_users_data", AsyncMock(side_effect=OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        await handler_posts.confirm_post_handler(query.as_update(), context)
    await handler_posts.confirm_post_handler(query.as_update(), context)
    assert query.answers[-1][0] == (MESSAGES["INVALID_OR_STALE_ACTION"],)
    api.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_with_lost_response_sends_once_and_rejects_retry_after_restart(monkeypatch):
    users_data[1] = UserData(api_key="key", draft_title="Title", draft_parts=["body"])
    transport = AsyncMock(side_effect=httpx.ReadTimeout("response lost after create"))
    context = FakeContext()
    query = FakeQuery()
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        monkeypatch.setattr(handler_utils, "_http_client", client)
        await handler_posts._submit_create_post(
            query, context, {"title": "Title", "body": "body", "published_at": None}
        )
        assert query.edits[-1] == (MESSAGES["CREATE_OUTCOME_UNKNOWN"], {})
        await storage.load_users_data()
        assert users_data[1].draft_parts == ["body"]
        retry_id = users_data[1].last_action["retry_id"]
        retry = FakeQuery(data=f"retry:create:{retry_id}")
        await handler_settings.retry_handler(retry.as_update(), context)
        assert retry.edits[-1] == (MESSAGES["CREATE_OUTCOME_UNKNOWN"], {})
    transport.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_update_normalizes_legacy_payload_without_overwriting_the_draft(monkeypatch):
    users_data[1] = UserData(
        api_key="key",
        last_action={
            "type": "update", "slug": "original", "retry_id": "update-id",
            "rejected": True, "fingerprint": POST_TARGET.fingerprint,
            "payload": {"title": "Edited", "body": "body", "slug": "invalid slug"},
        },
    )
    submit = AsyncMock()
    monkeypatch.setattr(handler_settings, "_submit_update_post", submit)
    query = FakeQuery(data="retry:update:update-id")
    context = FakeContext()
    context.user_data[K_TITLE] = "Current draft"

    await handler_settings.retry_handler(query.as_update(), context)

    submit.assert_awaited_once_with(
        query, context, "original", {"title": "Edited", "body": "body", "published_at": None},
        fingerprint=POST_TARGET.fingerprint,
    )
    assert context.user_data[K_TITLE] == "Current draft"


@pytest.mark.asyncio
@pytest.mark.parametrize("used_legacy_action", [False, True])
async def test_unverified_slug_rename_cannot_be_retried_after_restart(monkeypatch, used_legacy_action):
    payload = {"title": "Edited", "body": "body", "published_at": None, "slug": "renamed"}
    user = UserData(api_key="key")
    users_data[1] = user
    context = FakeContext()
    context.user_data[K_POSTS_CACHE] = {"posts": []}
    query = FakeQuery()
    post = {"slug": "original", "title": "Original", "body": "Original", "published_at": None}
    transport = AsyncMock(side_effect=[
        httpx.Response(200, json=post), httpx.Response(200, json=post), httpx.ReadTimeout("response lost after rename"),
    ])
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        monkeypatch.setattr(handler_utils, "_http_client", client)
        if used_legacy_action:
            user.last_action = {"type": "update", "slug": "original", "retry_id": "unverified", "payload": payload}
            await storage.save_users_data()
        else:
            await handler_posts._submit_update_post(
                query, context, "original", payload, fingerprint=handler_state.post_fingerprint(post)
            )
            assert query.edits[-1] == (MESSAGES["UPDATE_OUTCOME_UNKNOWN"], {})
            assert K_POSTS_CACHE not in context.user_data
        await storage.load_users_data()
        retry_id = users_data[1].last_action["retry_id"]
        retry = FakeQuery(data=f"retry:update:{retry_id}")
        await handler_settings.retry_handler(retry.as_update(), context)
        assert retry.edits[-1] == (MESSAGES["UPDATE_OUTCOME_UNKNOWN"], {})
    assert [call.args[0].method for call in transport.await_args_list] == (
        [] if used_legacy_action else ["GET", "GET", "PATCH"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["update", "togglepub"])
async def test_post_changed_during_retry_save_is_not_patched(monkeypatch, action):
    previous = {"type": "delete", "slug": "older-post", "retry_id": "earlier", "rejected": True}
    users_data[1] = UserData(api_key="key", last_action=previous)
    post = {"slug": "post", "title": "Original", "body": "Original body", "published_at": None}
    fingerprint = handler_state.post_fingerprint(post)
    current = post

    async def read(method, *args, **kwargs):
        assert method == "GET"
        return httpx.Response(200), current

    async def save_during_replacement(*, updated_retry=None):
        nonlocal current
        if updated_retry is not None:
            current = {**post, "title": "Replacement", "body": "Other post"}
        await storage.save_users_data(updated_retry=updated_retry)

    api = AsyncMock(side_effect=read)
    monkeypatch.setattr(handler_state, "api_call", api)
    monkeypatch.setattr(handler_state, "save_users_data", save_during_replacement)
    monkeypatch.setattr(handler_posts, "api_call", api)
    monkeypatch.setattr(handler_lists, "api_call", api)
    query = FakeQuery()
    context = FakeContext()
    if action == "update":
        await handler_posts._submit_update_post(
            query, context, "post", {"title": "Edited", "body": "Edited body", "published_at": None},
            fingerprint=fingerprint,
        )
    else:
        await handler_lists.apply_publish_toggle(
            query, context, "post", {"published_at": "2026-06-27"}, fingerprint=fingerprint,
        )

    assert api.await_count == 2
    assert query.edits[-1][0] == MESSAGES["POST_ACTION_STALE"]
    await storage.load_users_data()
    assert users_data[1].last_action == previous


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
    assert query.answers[-1][0] == (MESSAGES["INVALID_OR_STALE_ACTION"],)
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
    assert query.answers[-1][0] == (MESSAGES["INVALID_OR_STALE_ACTION"],)
    assert users_data[1].last_action == last_action


@pytest.mark.asyncio
async def test_undo_cancels_a_delete_while_its_attempt_is_being_saved(monkeypatch):
    users_data[1] = UserData(api_key="key")
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    save_started = asyncio.Event()
    finish_save = asyncio.Event()

    async def hold_save(*, updated_retry):
        save_started.set()
        await finish_save.wait()
        await storage.save_users_data(updated_retry=updated_retry)

    monkeypatch.setattr(handler_state, "save_users_data", hold_save)
    query = FakeQuery()
    scheduling = asyncio.create_task(handler_delete.schedule_delete_with_undo(query.as_update(), context, POST_TARGET))
    try:
        await asyncio.wait_for(save_started.wait(), 2)
        undo_callback = query.edits[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data
        undo = FakeQuery(data=undo_callback)
        await handler_delete.undo_delete_handler(undo.as_update(), context)
        assert undo.edits[-1][0] == MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="post")
    finally:
        finish_save.set()
        await scheduling
    assert app.job_queue.jobs() == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback_fails_once", [False, True])
async def test_delete_retry_restored_if_telegram_does_not_show_undo(monkeypatch, rollback_fails_once):
    last_action = {
        "type": "delete", "slug": "post", "retry_id": "last-attempt",
        "rejected": True, "fingerprint": POST_TARGET.fingerprint,
    }
    users_data[1] = UserData(api_key="key", last_action=last_action)
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    query = FakeQuery(data="retry:delete:last-attempt")
    replace_file = storage.os.replace
    writes = 0

    def replace_users_file(source, destination):
        nonlocal writes
        writes += 1
        if rollback_fails_once and writes == 2:
            raise OSError("transient rollback failure")
        return replace_file(source, destination)

    monkeypatch.setattr(storage.os, "replace", replace_users_file)

    async def telegram_rejects_edit(*args, **kwargs):
        assert app.job_queue.jobs() == ()
        raise BadRequest("Message to edit not found")

    query.edit_message_text = telegram_rejects_edit
    with pytest.raises(BadRequest):
        await handler_settings.retry_handler(query.as_update(), context)

    assert app.job_queue.jobs() == ()
    assert writes == (3 if rollback_fails_once else 2)
    assert users_data[1].last_action == last_action
    await storage.load_users_data()
    assert users_data[1].last_action == last_action


@pytest.mark.asyncio
async def test_lost_countdown_edit_response_does_not_restore_retry(monkeypatch):
    users_data[1] = UserData(api_key="key", last_action={
        "type": "delete", "slug": "post", "retry_id": "old-retry",
        "rejected": True, "fingerprint": POST_TARGET.fingerprint,
    })
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    query = FakeQuery(data="retry:delete:old-retry")
    original_edit = query.edit_message_text
    notify = AsyncMock()
    monkeypatch.setattr(handler_delete, "notify_delete_result", notify)

    async def edit_and_lose_response(*args, **kwargs):
        await original_edit(*args, **kwargs)
        raise NetworkError("response lost after the edit")

    query.edit_message_text = edit_and_lose_response
    with pytest.raises(NetworkError):
        await handler_settings.retry_handler(query.as_update(), context)

    notify.assert_awaited_once_with(context, 10, 20, MESSAGES["DELETE_NOT_QUEUED"].format(slug="post"), owner=ANY)
    await storage.load_users_data()
    replay = FakeQuery(data=query.data)
    await handler_settings.retry_handler(replay.as_update(), context)
    assert replay.answers[-1][0] == (MESSAGES["INVALID_OR_STALE_ACTION"],)
    assert app.job_queue.jobs() == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["delivery", "save"])
async def test_failed_delete_replacement_preserves_original_undo(monkeypatch, failure):
    user = users_data[1] = UserData(api_key="key")
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    initial = FakeQuery()
    await handler_delete.schedule_delete_with_undo(initial.as_update(), context, POST_TARGET)
    (original,) = app.job_queue.jobs()
    original_action = user.last_action
    original_undo = initial.edits[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data
    replacement = FakeQuery()
    if failure == "delivery":
        replacement.edit_message_text = AsyncMock(side_effect=BadRequest("Message to edit not found"))
        expected_error = BadRequest
    else:
        monkeypatch.setattr(handler_state, "save_users_data", AsyncMock(side_effect=OSError("disk full")))
        expected_error = OSError

    with monkeypatch.context() as terminal:
        terminal.setattr(handler_delete, "notify_delete_result", AsyncMock())
        with pytest.raises(expected_error):
            await handler_delete.schedule_delete_with_undo(replacement.as_update(), context, POST_TARGET)

    assert app.job_queue.jobs() == (original,)
    assert user.last_action is original_action
    undo = FakeQuery(data=original_undo)
    await handler_delete.undo_delete_handler(undo.as_update(), context)
    assert undo.edits[-1][0] == MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="post")
    assert app.job_queue.jobs() == ()


@pytest.mark.asyncio
async def test_undo_during_second_delete_save_preserves_first_rejection(monkeypatch, due_delete_job):
    user = users_data[1] = UserData(api_key="key")
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    monkeypatch.setattr(handler_delete, "_read_delete_target", AsyncMock(return_value=(POST_TARGET, None)))
    await handler_delete.schedule_delete_with_undo(FakeQuery().as_update(), context, POST_TARGET)
    (original,) = app.job_queue.jobs()
    old_retry = user.last_action["retry_id"]
    original.schedule_removal()
    deleting, reject, saving, finish_save = (asyncio.Event() for _ in range(4))
    notify = AsyncMock()
    deliver = handler_delete.notify_delete_result

    async def capture_result(*args, **kwargs):
        if kwargs.get("query") is not None:
            await deliver(*args, **kwargs)
        else:
            await notify(*args, **kwargs)

    async def reject_delete(*args, **kwargs):
        deleting.set()
        await reject.wait()
        return httpx.Response(403), None

    async def hold_save(*, updated_retry):
        saving.set()
        await finish_save.wait()
        await storage.save_users_data(updated_retry=updated_retry)

    monkeypatch.setattr(handler_delete, "api_call", reject_delete)
    monkeypatch.setattr(handler_delete, "notify_delete_result", capture_result)
    executing = asyncio.create_task(handler_delete.execute_delete_job(CallbackContext.from_job(due_delete_job(original), app)))
    await asyncio.wait_for(deleting.wait(), 2)
    monkeypatch.setattr(handler_state, "save_users_data", hold_save)
    second = FakeQuery()
    second.message.message_id = 21
    target = handler_delete.DeleteTarget("key", "other-post", POST_TARGET.fingerprint)
    scheduling = asyncio.create_task(handler_delete.schedule_delete_with_undo(second.as_update(), context, target))
    try:
        await asyncio.wait_for(saving.wait(), 2)
        undo = FakeQuery(data=second.edits[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data)
        await handler_delete.undo_delete_handler(undo.as_update(), context)
        reject.set()
        await asyncio.sleep(0)
        notify.assert_not_awaited()
    finally:
        reject.set()
        finish_save.set()
        await asyncio.gather(scheduling, executing)

    keyboard = notify.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].callback_data == f"retry:delete:{old_retry}"
    await storage.load_users_data()
    assert users_data[1].last_action["retry_id"] == old_retry
    assert users_data[1].last_action["rejected"] is True
    assert app.job_queue.jobs() == ()


@pytest.mark.asyncio
async def test_undo_of_armed_deletes_restores_the_first_pending_attempt(monkeypatch, due_delete_job):
    user = users_data[1] = UserData(api_key="key")
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    monkeypatch.setattr(handler_delete, "_read_delete_target", AsyncMock(return_value=(POST_TARGET, None)))
    monkeypatch.setattr(handler_delete, "api_call", AsyncMock(return_value=(httpx.Response(403), None)))
    notify = AsyncMock()
    monkeypatch.setattr(handler_delete, "notify_delete_result", notify)
    await handler_delete.schedule_delete_with_undo(FakeQuery().as_update(), context, POST_TARGET)
    (first,) = app.job_queue.jobs()
    first_action = user.last_action

    later = []
    for message_id, slug in enumerate(("second-post", "third-post"), 21):
        query = FakeQuery()
        query.message.message_id = message_id
        target = handler_delete.DeleteTarget("key", slug, POST_TARGET.fingerprint)
        await handler_delete.schedule_delete_with_undo(query.as_update(), context, target)
        later.append(query.edits[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data)

    for data in later:
        undo = FakeQuery(data=data)
        await handler_delete.undo_delete_handler(undo.as_update(), context)
    assert app.job_queue.jobs() == (first,)
    assert user.last_action is first_action

    first.schedule_removal()
    await handler_delete.execute_delete_job(CallbackContext.from_job(due_delete_job(first), app))
    keyboard = notify.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].callback_data == f"retry:delete:{first_action['retry_id']}"
    await storage.load_users_data()
    assert users_data[1].last_action == {**first_action, "rejected": True}


@pytest.mark.asyncio
async def test_undo_during_retry_delivery_cannot_restore_the_used_retry():
    initial = {
        "type": "delete", "slug": "post", "retry_id": "rejected-attempt",
        "rejected": True, "fingerprint": POST_TARGET.fingerprint,
    }
    users_data[1] = UserData(api_key="key", last_action=initial)
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    sent = asyncio.Event()
    release = asyncio.Event()
    retry_button = handler_state.retry_callback_data("delete", initial["retry_id"])
    query = FakeQuery(data=retry_button)
    edit = query.edit_message_text

    async def hold_delivery(*args, **kwargs):
        await edit(*args, **kwargs)
        sent.set()
        await release.wait()

    query.edit_message_text = hold_delivery
    task = asyncio.create_task(handler_settings.retry_handler(query.as_update(), context))
    try:
        await asyncio.wait_for(sent.wait(), 2)
        undo_button = query.edits[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data
        undo = FakeQuery(data=undo_button)
        await handler_delete.undo_delete_handler(undo.as_update(), context)
        assert undo.edits[-1][0] == MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="post")
    finally:
        release.set()
        await task

    await storage.load_users_data()
    context.user_data.pop("last_tap")
    stale = FakeQuery(data=retry_button)
    await handler_settings.retry_handler(stale.as_update(), context)
    assert stale.answers[-1][0] == (MESSAGES["INVALID_OR_STALE_ACTION"],)
    assert not stale.edits
    assert app.job_queue.jobs() == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_unverified_delete_cannot_be_retried_after_reload(monkeypatch, legacy, due_delete_job):
    monkeypatch.setattr(handler_delete, "_read_delete_target", AsyncMock(return_value=(POST_TARGET, None)))
    users_data[1] = UserData(api_key="key")
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    transport = AsyncMock(side_effect=httpx.ReadTimeout("response lost after delete"))
    notify = AsyncMock()
    monkeypatch.setattr(handler_delete, "notify_delete_result", notify)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        monkeypatch.setattr(handler_utils, "_http_client", client)
        if legacy:
            users_data[1].last_action = {"type": "delete", "slug": "post", "retry_id": "legacy"}
            await storage.save_users_data()
        else:
            context.user_data[K_POSTS_CACHE] = {"posts": []}
            await handler_delete.schedule_delete_with_undo(FakeQuery().as_update(), context, POST_TARGET)
            (job,) = app.job_queue.jobs()
            job.schedule_removal()
            await handler_delete.execute_delete_job(CallbackContext.from_job(due_delete_job(job), app))
            assert notify.await_args.args[-1] == MESSAGES["DELETE_OUTCOME_UNKNOWN"].format(slug="post")
            assert notify.await_args.kwargs["reply_markup"] is None
            assert K_POSTS_CACHE not in context.user_data

        await storage.load_users_data()
        retry_id = users_data[1].last_action["retry_id"]
        retry = FakeQuery(data=handler_state.retry_callback_data("delete", retry_id))
        await handler_settings.retry_handler(retry.as_update(), context)
        assert retry.edits[-1][0] == MESSAGES["DELETE_OUTCOME_UNKNOWN"].format(slug="post")
    assert app.job_queue.jobs() == ()
    assert transport.await_count == (0 if legacy else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("after_retry", [False, True])
async def test_changed_delete_target_is_never_sent_to_delete_endpoint(monkeypatch, after_retry, due_delete_job):
    users_data[1] = UserData(api_key="key")
    app = Application.builder().token("123:offline").build()
    context = CallbackContext(app, user_id=1)
    post = {"slug": "post", "title": "Original", "body": "Original body", "published_at": None}
    methods = []

    async def api(method, api_key, **kwargs):
        methods.append(method)
        if method == "GET":
            return httpx.Response(200), post
        return httpx.Response(403), None

    monkeypatch.setattr(handler_delete, "api_call", api)
    notify = AsyncMock()
    monkeypatch.setattr(handler_delete, "notify_delete_result", notify)
    message = FakeMessage("/delete post")
    update = SimpleNamespace(
        message=message, callback_query=None, effective_user=message.from_user,
        effective_chat=SimpleNamespace(id=10, type="private"),
    )
    context.args = ["post"]
    await handler_delete.delete_command(update, context)
    approve = FakeQuery(data=message.replies[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data)
    await handler_delete.confirm_delete_handler(approve.as_update(), context)
    (job,) = app.job_queue.jobs()
    job.schedule_removal()
    if after_retry:
        await handler_delete.execute_delete_job(CallbackContext.from_job(due_delete_job(job), app))
        retry_button = notify.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        await storage.load_users_data()
        context.user_data.pop("last_tap")
        retry = FakeQuery(data=retry_button)
        await handler_settings.retry_handler(retry.as_update(), context)
        (job,) = app.job_queue.jobs()
        job.schedule_removal()

    post = {**post, "title": "Replacement", "body": "Different post"}
    await handler_delete.execute_delete_job(CallbackContext.from_job(due_delete_job(job), app))
    assert methods == (["GET", "GET", "DELETE", "GET"] if after_retry else ["GET", "GET"])
    assert notify.await_args.args[-1] == MESSAGES["DELETE_TARGET_CHANGED"].format(slug="post")
    assert not notify.await_args.kwargs.get("reply_markup")


@pytest.mark.asyncio
async def test_list_discards_response_overtaken_by_invalidation(monkeypatch):
    users_data[1] = UserData(api_key="key")
    context = FakeContext()
    waiting = asyncio.Event()
    release = asyncio.Event()
    requests = []

    async def read(*args, **kwargs):
        requests.append(args)
        if len(requests) == 1:
            waiting.set()
            await release.wait()
            return httpx.Response(200), {"post_list": [{"slug": "deleted"}]}
        return httpx.Response(200), {"post_list": []}

    monkeypatch.setattr(handler_lists, "api_call", read)
    list_task = asyncio.create_task(handler_lists.fetch_posts_for_user(1, context))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        handler_state.invalidate_posts_cache(context)
    finally:
        release.set()
    posts, _ = await list_task
    cached_posts, _ = await handler_lists.fetch_posts_for_user(1, context)
    assert posts == cached_posts == []
    assert len(requests) == 2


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
    post = {"slug": "old-post", "title": "Old post", "body": "Body", "published_at": "2026-06-09"}
    api_call = AsyncMock(side_effect=[
        (httpx.Response(200), post),
        (httpx.Response(200), post),
        (httpx.Response(400), None),
        (httpx.Response(200), post),
        (httpx.Response(200), post),
        (httpx.Response(204), None),
        (httpx.Response(200), []),
    ])
    monkeypatch.setattr(handler_lists, "api_call", api_call)
    monkeypatch.setattr(handler_state, "api_call", api_call)
    monkeypatch.setattr(handler_posts, "api_call", api_call)
    context = FakeContext()
    token = handler_state.token_for_slug(context, "old-post", fingerprint=handler_state.post_fingerprint(post))
    toggle = FakeQuery(data=f"{CB_TOGGLEPUB_PREFIX}unpublish:{token}")

    await handler_lists.toggle_publish_handler(toggle.as_update(), context)

    retry = toggle.edits[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data
    assert retry == f"retry:togglepub:{users_data[1].last_action['retry_id']}"
    assert users_data[1].last_action["payload"] == {"published_at": None}
    context.user_data.pop("last_tap")
    query = FakeQuery(data=retry)
    await handler_settings.retry_handler(query.as_update(), context)

    assert [call.args[0] for call in api_call.await_args_list] == ["GET", "GET", "PATCH", "GET", "GET", "PATCH", "GET"]
    assert api_call.await_args_list[2] == api_call.await_args_list[5]
    assert context.user_data[K_POSTS_CACHE]["posts"] == []
    assert users_data[1].last_action == {}
    assert query.edits[-1][1]["parse_mode"] == "MarkdownV2"


@pytest.mark.asyncio
async def test_status_command_skips_json_parse_and_enforces_cooldown(monkeypatch):
    users_data[1] = UserData(api_key="key")
    api_call = AsyncMock(return_value=(httpx.Response(200), None))
    monkeypatch.setattr(handler_settings, "api_call", api_call)
    context = FakeContext()
    message = FakeMessage("/status")
    message.chat_id = 10
    update = SimpleNamespace(
        message=message,
        callback_query=None,
        effective_user=message.from_user,
        effective_chat=SimpleNamespace(id=10, type="private"),
    )

    await handler_settings.status_command(update, context)
    await handler_settings.status_command(update, context)

    api_call.assert_awaited_once()
    assert api_call.await_args.kwargs["parse_json"] is False
    assert message.replies[-1][0] == MESSAGES["PLEASE_WAIT"]


def test_token_for_slug_evicts_oldest_entries_past_cap(monkeypatch):
    monkeypatch.setattr(handler_state, "MAX_POST_TOKENS", 2)
    context = FakeContext()

    t1 = handler_state.token_for_slug(context, "first")
    t2 = handler_state.token_for_slug(context, "second")
    t3 = handler_state.token_for_slug(context, "third")

    assert handler_state.resolve_managed_slug(context, t1) is None
    assert handler_state.resolve_managed_slug(context, t2) == "second"
    assert handler_state.resolve_managed_slug(context, t3) == "third"
    assert len(context.user_data["tokens"]) == 2
    assert len(context.user_data["rev_tokens"]) == 2


@pytest.mark.asyncio
async def test_fetch_posts_drops_expired_cache_and_schedules_eviction(monkeypatch):
    users_data[1] = UserData(api_key="key")
    scheduled = []

    class FakeJob:
        def __init__(self, cb, data=None):
            self.cb = cb
            self.data = data
            self.removed = False

        def schedule_removal(self):
            self.removed = True

    class FakeJobQueue:
        def run_once(self, cb, delay, **kwargs):
            job = FakeJob(cb, data=kwargs.get("data"))
            scheduled.append((job, delay, kwargs))
            return job

    context = FakeContext()
    context.job_queue = FakeJobQueue()
    context.user_data[K_POSTS_CACHE] = {"ts": -100.0, "posts": [{"slug": "stale"}]}
    monkeypatch.setattr(handler_lists, "api_call", AsyncMock(return_value=(httpx.Response(500), None)))

    posts, _ = await handler_lists.fetch_posts_for_user(1, context)
    assert posts is None
    assert K_POSTS_CACHE not in context.user_data

    monkeypatch.setattr(handler_lists, "api_call", AsyncMock(return_value=(httpx.Response(200), [{"slug": "live"}])))
    posts, _ = await handler_lists.fetch_posts_for_user(1, context)
    assert posts == [{"slug": "live"}]
    assert len(scheduled) == 1

    context.job = scheduled[0][0]
    await scheduled[0][0].cb(context)
    assert K_POSTS_CACHE not in context.user_data


@pytest.mark.asyncio
async def test_draft_undo_and_size_cap_without_duplicate_undo_stack(monkeypatch):
    monkeypatch.setattr(handler_drafts, "schedule_users_data_save", AsyncMock())
    monkeypatch.setattr(handler_drafts, "MAX_DRAFT_CHARS", 10)
    users_data[1] = UserData(api_key="key", draft_title="T")
    context = FakeContext()

    assert await handler_drafts._append_draft_part(context, 1, "12345") is True
    assert await handler_drafts._append_draft_part(context, 1, "678901") is False
    assert users_data[1].draft_parts == ["12345"]
    assert users_data[1].undo_stack == []
    assert K_UNDO_STACK not in context.user_data

    query = FakeQuery(user_id=1)
    await handler_drafts.draft_undo_cb(query.as_update(), context)
    assert users_data[1].draft_parts == []
    assert query.edits[-1][0] == MESSAGES["REMOVED_LAST_CHUNK"]


def test_undo_update_queue_only_fast_paths_active_pending_delete(monkeypatch):
    import mataroa
    from telegram import Update

    created = []
    queue = mataroa.UndoUpdateQueue()
    queue.application = SimpleNamespace(
        running=True,
        user_data={1: {"pending_deletes": {"undodel:live": object()}}},
        create_task=lambda coro, **kwargs: created.append((coro, kwargs)),
        process_update=lambda item: ("processed", item),
    )

    def make_update(user_id: int, data: str) -> Update:
        return Update.de_json(
            {
                "update_id": 1,
                "callback_query": {
                    "id": "cb1",
                    "from": {"id": user_id, "is_bot": False, "first_name": "U"},
                    "chat_instance": "ci",
                    "data": data,
                },
            },
            bot=None,
        )

    queue.put_nowait(make_update(1, "undodel:unknown"))
    queue.put_nowait(make_update(2, "undodel:live"))
    assert len(created) == 0
    assert queue.qsize() == 2

    queue.put_nowait(make_update(1, "undodel:live"))
    assert len(created) == 1
    assert queue.qsize() == 2
