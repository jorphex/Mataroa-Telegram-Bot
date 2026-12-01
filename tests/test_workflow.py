import asyncio
import itertools
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from apscheduler.schedulers import base as scheduler_base
from telegram import Update, User
from telegram.error import BadRequest, NetworkError, RetryAfter
from telegram.ext import ExtBot, JobQueue
from telegram.request import HTTPXRequest

import handler_basic
import handler_delete
import handler_lists
import handler_posts
import handler_settings
import handler_state
import storage
from constants import (
    CB_CANCEL,
    CB_CHOICE_PUBLISH,
    CB_CONFIRM_DELETE,
    CB_DRAFT_BACK,
    CB_DRAFT_CLEAR,
    CB_DRAFT_OPEN_PREFIX,
    CB_DRAFT_REPLACE_PREFIX,
    CB_POST_RICH_PREVIEW,
    CB_SLUGSYNC,
    CB_SUBMIT_POST,
    CB_SUBMIT_UPDATE,
    CB_UPDATE_CHOICE_PUBLISH,
    CB_UPDATE_RICH_PREVIEW,
    K_POSTS_CACHE,
    MESSAGES,
)
from handler_state import token_for_slug
from handler_ui import build_manage_post_view
from mataroa import _build_application
from storage import UserData, users_data


@pytest_asyncio.fixture
async def telegram_chat(monkeypatch, due_delete_job):
    bot_user = User(id=123, first_name="Test bot", username="mataroa_test_bot", is_bot=True)
    user = User(id=1, first_name="Test user", is_bot=False)
    chat = {"id": user.id, "type": "private"}
    ids = itertools.count(1)
    errors = []
    sent_messages = []
    edits = AsyncMock()
    answers = AsyncMock()
    application = _build_application("123:offline")

    async def initialize(bot):
        object.__setattr__(bot, "_bot_user", bot_user)

    async def capture_error(update, context):
        errors.append(context.error)

    async def send_message(*args, **kwargs):
        sent = {"message_id": next(ids), "date": 0, "from": bot_user.to_dict(), "chat": chat, "text": kwargs["text"]}
        sent_messages.append(sent)
        return Update.de_json({"update_id": next(ids), "message": sent}, application.bot).message

    async def message(text, *, reply_to=None, in_chat=None):
        telegram_message = {
            "message_id": next(ids), "date": 0, "from": user.to_dict(), "chat": in_chat or chat, "text": text,
        }
        if reply_to is not None:
            telegram_message["reply_to_message"] = reply_to
        if text.startswith("/"):
            telegram_message["entities"] = [
                {"type": "bot_command", "offset": 0, "length": len(text.split()[0])}
            ]
        await process(message=telegram_message)

    async def tap(data, *, from_message=None, queued=False):
        application.user_data[user.id].pop("last_tap", None)
        await process(queued=queued, callback_query={
            "id": str(next(ids)), "from": user.to_dict(), "chat_instance": "offline", "data": data,
            "message": from_message or {
                "message_id": next(ids), "date": 0, "from": bot_user.to_dict(), "chat": chat, "text": "Keyboard",
            },
        })

    async def process(*, queued=False, **payload):
        update = Update.de_json({"update_id": next(ids), **payload}, application.bot)
        if queued:
            await application.update_queue.put(update)
        else:
            await application.process_update(update)

    async def read_delete_target(api_key, slug):
        return handler_delete.DeleteTarget(api_key, slug, "a" * 64), None

    monkeypatch.setattr(handler_delete, "_read_delete_target", read_delete_target)
    monkeypatch.setattr(ExtBot, "initialize", initialize)
    monkeypatch.setattr(ExtBot, "shutdown", AsyncMock())
    replies = AsyncMock(side_effect=send_message)
    monkeypatch.setattr(ExtBot, "send_message", replies)
    monkeypatch.setattr(ExtBot, "edit_message_text", edits)
    monkeypatch.setattr(ExtBot, "answer_callback_query", answers)
    application.remove_error_handler(handler_settings.error_handler)
    application.add_error_handler(capture_error)
    async with application:
        yield SimpleNamespace(
            application=application, message=message, tap=tap, replies=replies, edits=edits, answers=answers,
            errors=errors, sent_messages=sent_messages, due_delete_job=due_delete_job,
        )


def callback(output, action):
    keyboard = output.await_args.kwargs["reply_markup"].inline_keyboard
    return next(button.callback_data for row in keyboard for button in row if button.callback_data.startswith(f"{action}:"))


async def telegram_pre_send_failure(error_type=httpx.PoolTimeout):
    def unreachable(request):
        raise error_type("request did not get a connection", request=request)

    request = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(unreachable)})
    try:
        await request.do_request("https://example.invalid/telegram", "POST")
    finally:
        await request.shutdown()


def step_scheduler_clock(clock, offset):
    class SteppedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + offset

    clock.setattr(scheduler_base, "datetime", SteppedClock)
    clock.setattr(JobQueue, "_tz_now", lambda queue: SteppedClock.now(queue.scheduler.timezone))


async def run_scheduled_notification(application, name, *, miss_deadline=False, delivered=None):
    assert len(application.job_queue.get_jobs_by_name(name)) == 1
    await application.start()
    try:
        if miss_deadline:
            application.job_queue.scheduler.pause()
            await asyncio.sleep(2.2)
            application.job_queue.scheduler.resume()
        async with asyncio.timeout(4):
            if delivered is not None:
                await delivered.wait()
                return
            while application.job_queue.get_jobs_by_name(name):
                await asyncio.sleep(0.01)
    finally:
        await application.stop()


@pytest.mark.asyncio
async def test_rekey_ends_unfinished_delete_and_allows_new_delete(telegram_chat, monkeypatch):
    tg = telegram_chat
    schedule = AsyncMock()
    monkeypatch.setattr(handler_delete, "schedule_delete_with_undo", schedule)
    users_data[1] = UserData(api_key="old", settings={"confirm_before_delete": False})

    await tg.message("/delete")
    await tg.message("/start")
    await tg.message("new")
    await tg.message("same-slug")
    assert users_data[1].api_key == "new"
    schedule.assert_not_awaited()

    await tg.message("/delete")
    await tg.message("same-slug")
    assert schedule.await_args.args[2].slug == "same-slug"
    schedule.assert_awaited_once()
    assert not tg.errors


@pytest.mark.asyncio
async def test_delete_after_rekey_uses_only_the_new_confirmation(telegram_chat, monkeypatch):
    tg = telegram_chat
    schedule = AsyncMock()
    monkeypatch.setattr(handler_delete, "schedule_delete_with_undo", schedule)
    users_data[1] = UserData(
        api_key="old", draft_title="Draft",
        last_action={"type": "delete", "slug": "previous", "retry_id": "old-attempt", "rejected": True},
    )
    context = SimpleNamespace(user_data=tg.application.user_data[1])
    old_token = token_for_slug(context, "previous", fingerprint="a" * 64)
    context.user_data[K_POSTS_CACHE] = {"posts": ["previous"]}

    await tg.message("/delete previous")
    old_confirm = callback(tg.replies, CB_CONFIRM_DELETE)
    await tg.message("/start")
    await tg.message("new")
    await storage.load_users_data()
    assert users_data[1].api_key == "new" and users_data[1].draft_title == "Draft"
    assert K_POSTS_CACHE not in context.user_data
    await tg.tap("retry:delete:old-attempt")
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["NO_ACTION_TO_RETRY"]
    await tg.tap(f"delete:{old_token}")
    assert tg.edits.await_args.kwargs["text"] == MESSAGES["POST_ACTION_STALE"]
    token = token_for_slug(context, "current", fingerprint="a" * 64)
    await tg.tap(f"delete:{token}")
    assert tg.edits.await_args.kwargs["text"] == MESSAGES["CONFIRM_DELETE"].format(slug="current")
    current_confirm = callback(tg.edits, CB_CONFIRM_DELETE)
    await tg.tap(old_confirm)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["INVALID_OR_STALE_ACTION"]
    schedule.assert_not_awaited()
    await tg.tap(current_confirm)
    assert schedule.await_args.args[2].slug == "current"
    schedule.assert_awaited_once()
    assert not tg.errors


@pytest.mark.asyncio
async def test_edit_owns_text_and_cancel_preserves_draft(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", draft_title="Draft", draft_parts=["draft body"])
    get_post = AsyncMock(return_value=(httpx.Response(200), {"slug": "existing", "title": "Existing", "body": "existing body", "published_at": None}))
    monkeypatch.setattr(handler_posts, "api_call", get_post)
    await tg.message("/post")
    draft_cancel = callback(tg.replies, CB_CANCEL)
    draft_clear = callback(tg.replies, CB_DRAFT_CLEAR)

    await tg.message("/update")
    await tg.tap(draft_cancel)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["INVALID_OR_STALE_ACTION"]
    await tg.message("existing")
    assert get_post.await_args.args == ("GET", "key")
    assert get_post.await_args.kwargs["slug"] == "existing"
    await tg.tap(callback(tg.replies, CB_CANCEL))
    assert tg.edits.await_args.kwargs["text"] == MESSAGES["OP_CANCELLED"]

    await tg.message("/post")
    await tg.tap(draft_clear)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["INVALID_OR_STALE_ACTION"]
    assert users_data[1].draft_parts == ["draft body"]
    await tg.message("new draft chunk")
    assert users_data[1].draft_parts == ["draft body", "new draft chunk"]
    assert not tg.errors


@pytest.mark.asyncio
async def test_group_cancel_preserves_private_edit(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key")
    post = {"slug": "existing", "title": "Existing", "body": "Old body", "published_at": None}
    monkeypatch.setattr(handler_posts, "api_call", AsyncMock(return_value=(httpx.Response(200), post)))

    await tg.message("/update")
    await tg.message("existing")
    await tg.message("Edited title")
    group = {"id": -100123, "type": "supergroup", "title": "Offline group"}
    await tg.message("/cancel@mataroa_test_bot", in_chat=group)
    assert tg.sent_messages[-1]["text"] == MESSAGES["PRIVACY_DM"]

    await tg.message("Edited body")
    choice = tg.sent_messages[-1]
    await tg.tap(callback(tg.replies, CB_UPDATE_CHOICE_PUBLISH), from_message=choice)
    assert "Edited title" in tg.edits.await_args.kwargs["text"]
    assert "Edited body" in tg.edits.await_args.kwargs["text"]
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["delivered", "applied", "uncertain", "not_sent"])
async def test_slug_sync_recovers_from_a_preview_edit_failure(telegram_chat, monkeypatch, delivery):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key")
    post = {"slug": "existing", "title": "Existing", "body": "Old body", "published_at": None}
    monkeypatch.setattr(handler_posts, "api_call", AsyncMock(return_value=(httpx.Response(200), post)))
    submit = AsyncMock()
    monkeypatch.setattr(handler_posts, "_submit_update_post", submit)
    await tg.message("/update")
    await tg.message("existing")
    await tg.message("Edited title")
    await tg.message("Edited body")
    choice = tg.sent_messages[-1]
    await tg.tap(callback(tg.replies, CB_UPDATE_CHOICE_PUBLISH), from_message=choice)
    old_submit = callback(tg.edits, CB_SUBMIT_UPDATE)
    toggle = callback(tg.edits, CB_SLUGSYNC)

    if delivery == "not_sent":
        async def fail_before_send(**kwargs):
            await telegram_pre_send_failure()

        tg.edits.side_effect = fail_before_send
    elif delivery != "delivered":
        tg.edits.side_effect = NetworkError("Preview edit acknowledgement lost")
    await tg.tap(toggle, from_message=choice)
    new_submit = callback(tg.edits, CB_SUBMIT_UPDATE)
    assert new_submit != old_submit
    tg.edits.side_effect = None

    if delivery == "delivered":
        await tg.tap(old_submit, from_message=choice)
        assert tg.answers.await_args.kwargs["text"] == MESSAGES["INVALID_OR_STALE_ACTION"]
        submit.assert_not_awaited()
        await tg.tap(new_submit, from_message=choice)
    elif delivery == "applied":
        await tg.tap(new_submit, from_message=choice)
    elif delivery == "uncertain":
        await tg.tap(old_submit, from_message=choice)
        submit.assert_not_awaited()
        assert callback(tg.edits, CB_SUBMIT_UPDATE) == new_submit
        assert "sync ON" in tg.edits.await_args.kwargs["text"]
        await tg.tap(new_submit, from_message=choice)
    else:
        await tg.tap(old_submit, from_message=choice)
    submit.assert_awaited_once()
    payload = submit.await_args.args[3]
    assert payload.get("slug") == (None if delivery == "not_sent" else "edited-title")
    assert payload["body"] == "Edited body"
    if delivery == "not_sent":
        (error,) = tg.errors
        assert isinstance(error.__cause__, httpx.PoolTimeout)
    else:
        assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["new_workflow", "new_chunk", "cancelled", "unchanged"])
async def test_saved_draft_replace_binds_the_active_draft(telegram_chat, change):
    tg = telegram_chat
    user = users_data[1] = UserData(api_key="key")
    user.drafts["saved"] = {"title": "Saved draft", "parts": ["Saved body"], "updated_ts": 0}
    await tg.message("/post")
    await tg.message("Original title")
    await tg.message("Original body")
    await tg.message("/drafts")
    cards = tg.sent_messages[-1]
    await tg.tap(callback(tg.replies, CB_DRAFT_OPEN_PREFIX.rstrip(":")), from_message=cards)
    replace = callback(tg.edits, CB_DRAFT_REPLACE_PREFIX.rstrip(":"))
    if change == "new_workflow":
        await tg.message("/new New title | New body")
    elif change == "new_chunk":
        await tg.message("New chunk")
    elif change == "cancelled":
        await tg.tap(CB_DRAFT_BACK, from_message=cards)
    active = (user.draft_title, user.draft_parts[:])

    await tg.tap(replace, from_message=cards)
    if change == "unchanged":
        assert (user.draft_title, user.draft_parts) == ("Saved draft", ["Saved body"])
        await tg.tap(replace, from_message=cards)
    else:
        assert (user.draft_title, user.draft_parts) == active
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["INVALID_OR_STALE_ACTION"]
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("updating", [False, True])
@pytest.mark.parametrize("delivery", ["applied", "old_choice_visible"])
async def test_first_preview_recovers_from_lost_acknowledgement(telegram_chat, monkeypatch, updating, delivery):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", drafts={"saved": {"title": "Saved", "parts": ["Other body"]}})
    post = {"slug": "existing", "title": "Existing", "body": "Old body", "published_at": None}
    writes = []

    async def api(method, api_key, **kwargs):
        if method == "GET":
            return httpx.Response(200), post
        writes.append((method, kwargs["payload"]))
        return httpx.Response(204), None

    monkeypatch.setattr(handler_posts, "api_call", api)
    monkeypatch.setattr(handler_state, "api_call", api)
    rich = AsyncMock()
    monkeypatch.setattr(ExtBot, "do_api_request", rich)
    if updating:
        await tg.message("/update")
        await tg.message("existing")
        await tg.message("New title")
        await tg.message("Preview body")
        choose, submit_action, rich_action = CB_UPDATE_CHOICE_PUBLISH, CB_SUBMIT_UPDATE, CB_UPDATE_RICH_PREVIEW
    else:
        await tg.message("/new New title | Preview body")
        choose, submit_action, rich_action = CB_CHOICE_PUBLISH, CB_SUBMIT_POST, CB_POST_RICH_PREVIEW
    card = tg.sent_messages[-1]
    choice = callback(tg.replies, choose)
    tg.edits.side_effect = NetworkError("First preview acknowledgement lost")
    await tg.tap(choice, from_message=card)
    first_submit = callback(tg.edits, submit_action)
    first_rich = callback(tg.edits, rich_action)
    tg.edits.side_effect = None

    if delivery == "old_choice_visible":
        await tg.tap(choice, from_message=card)
        fresh_submit = callback(tg.edits, submit_action)
        fresh_rich = callback(tg.edits, rich_action)
        assert first_submit != fresh_submit
        await tg.tap(first_submit, from_message=card)
        await tg.tap(first_rich, from_message=card)
        assert not writes
        rich.assert_not_awaited()
        if not updating:
            await tg.message("/drafts")
            drafts = tg.sent_messages[-1]
            await tg.tap(callback(tg.replies, "draft:open"), from_message=drafts)
            await tg.tap(callback(tg.edits, "draft:replace"), from_message=drafts)
        await tg.tap(fresh_rich, from_message=card)
        html = rich.await_args.kwargs["api_kwargs"]["rich_message"]["html"]
        assert "Preview body" in html and "Other body" not in html
    else:
        fresh_submit = first_submit
    await tg.tap(fresh_submit, from_message=card)
    await tg.tap(fresh_submit, from_message=card)
    ((method, payload),) = writes
    assert method == ("PATCH" if updating else "POST")
    assert payload["title"] == "New title" and payload["body"] == "Preview body"
    if not updating and delivery == "old_choice_visible":
        assert users_data[1].draft_parts == ["Other body"]
    assert not tg.errors


@pytest.mark.asyncio
async def test_failed_switch_never_routes_text_to_previous_delete(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    schedule = AsyncMock()
    monkeypatch.setattr(handler_delete, "schedule_delete_with_undo", schedule)

    await tg.message("/delete")
    tg.replies.side_effect = NetworkError("prompt failed")
    await tg.message("/update")
    tg.replies.side_effect = None
    await tg.message("same-slug")
    schedule.assert_not_awaited()
    (error,) = tg.errors
    assert isinstance(error, NetworkError)


@pytest.mark.asyncio
async def test_setup_replies_are_bound_to_the_current_api_key_prompt(telegram_chat):
    tg = telegram_chat
    users_data[1] = UserData(api_key="old-key", draft_title="Draft", draft_parts=["draft body"])
    await tg.message("/start")
    old_prompt = tg.sent_messages[-1]
    await tg.message("/post")
    draft_prompt = tg.sent_messages[-1]
    await tg.message("fake-secret", reply_to=old_prompt)
    assert tg.sent_messages[-1]["text"] == MESSAGES["STALE_API_KEY_PROMPT"]
    assert users_data[1].draft_parts == ["draft body"]
    await tg.message("more draft text", reply_to=draft_prompt)
    assert users_data[1].draft_parts == ["draft body", "more draft text"]

    await tg.message("/start")
    current_prompt = tg.sent_messages[-1]
    await tg.message("more draft text", reply_to=draft_prompt)
    await tg.message("expired-key", reply_to=old_prompt)
    assert users_data[1].api_key == "old-key"
    await tg.message("current-key", reply_to=current_prompt)
    assert users_data[1].api_key == "current-key"
    assert not tg.errors


@pytest.mark.asyncio
async def test_reply_to_cancelled_setup_message_does_not_enter_draft(telegram_chat):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", draft_title="Draft", draft_parts=["draft body"])
    await tg.message("/start")
    setup = tg.sent_messages[-1]
    await tg.tap(callback(tg.replies, CB_CANCEL), from_message=setup)
    edit = tg.edits.await_args.kwargs
    assert edit["message_id"] == setup["message_id"]
    assert edit["text"] == MESSAGES["API_KEY_SETUP_CANCELLED"]
    await tg.message("/post")
    await tg.message("fake-secret", reply_to={**setup, "text": edit["text"]})
    assert tg.sent_messages[-1]["text"] == MESSAGES["STALE_API_KEY_PROMPT"]
    await tg.message("fake-legacy-secret", reply_to={**setup, "text": MESSAGES["OP_CANCELLED"]})
    assert tg.sent_messages[-1]["text"] == MESSAGES["INVALID_OR_STALE_ACTION"]
    assert users_data[1].draft_parts == ["draft body"]
    assert not tg.errors


@pytest.mark.asyncio
async def test_expired_delete_prompt_cannot_queue_delete_on_rekeyed_blog(telegram_chat, monkeypatch):
    tg = telegram_chat
    schedule = AsyncMock()
    monkeypatch.setattr(handler_delete, "schedule_delete_with_undo", schedule)
    users_data[1] = UserData(api_key="old", settings={"confirm_before_delete": False})

    await tg.message("/delete")
    expired = tg.sent_messages[-1]
    await tg.message("/start")
    await tg.message("new")
    await tg.message("/delete")
    current = tg.sent_messages[-1]
    await tg.message("shared-slug", reply_to=expired)
    schedule.assert_not_awaited()
    assert tg.sent_messages[-1]["text"] == MESSAGES["STALE_DELETE_PROMPT"]
    await tg.message("shared-slug", reply_to=current)
    assert schedule.await_args.args[2].slug == "shared-slug"
    schedule.assert_awaited_once()
    assert not tg.errors


@pytest.mark.asyncio
async def test_failed_typed_delete_ends_text_prompt(telegram_chat, monkeypatch):
    tg = telegram_chat
    previous = {"type": "delete", "slug": "previous", "retry_id": "last-attempt", "rejected": True}
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False}, last_action=previous)
    terminal = MESSAGES["DELETE_NOT_QUEUED"].format(slug="first-post")
    await tg.message("/delete")
    with monkeypatch.context() as failure:
        failure.setattr(handler_state, "save_users_data", AsyncMock(side_effect=OSError("disk full")))
        await tg.message("first-post")
    displayed, corrected = (call.kwargs for call in tg.edits.await_args_list)
    assert displayed["text"].startswith("🗑️ Deleting")
    assert corrected["text"] == terminal and corrected["reply_markup"] is None
    assert len(tg.errors) == 1
    assert not tg.application.job_queue.jobs()
    assert users_data[1].last_action == previous
    count = len(tg.sent_messages)
    await tg.message("different-post")
    assert len(tg.sent_messages) == count
    assert not tg.application.job_queue.jobs()
    await tg.message("/delete different-post")
    (new_delete,) = tg.application.job_queue.jobs()
    assert new_delete.data["slug"] == "different-post"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["delete", "togglepub"])
async def test_manage_controls_refuse_changed_post_version(telegram_chat, monkeypatch, action):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    context = SimpleNamespace(user_data=tg.application.user_data[1])
    post = {"slug": "post", "title": "Original", "body": "Original", "published_at": "2026-06-09"}
    _, markup = build_manage_post_view(post, "post", context)
    control = next(
        button for row in markup.inline_keyboard for button in row
        if button.callback_data and button.callback_data.startswith(f"{action}:")
    )
    current = {**post, "published_at": None} if action == "togglepub" else {**post, "title": "Replacement"}
    api = AsyncMock(return_value=(httpx.Response(200), current))
    record = AsyncMock()
    monkeypatch.setattr(handler_lists, "api_call", api)
    monkeypatch.setattr(handler_state, "api_call", api)
    monkeypatch.setattr(handler_state, "record_retry_action", record)
    monkeypatch.setattr(handler_delete, "api_call", api)

    if action == "delete":
        replacement = handler_delete.DeleteTarget("key", "post", handler_state.post_fingerprint(current))
        monkeypatch.setattr(handler_delete, "_read_delete_target", AsyncMock(return_value=(replacement, None)))
    else:
        assert control.text == MESSAGES["BUTTON_UNPUBLISH"]
    await tg.tap(control.callback_data)
    assert tg.edits.await_args.kwargs["text"] == MESSAGES["POST_ACTION_STALE"]
    assert all(call.args[0] == "GET" for call in api.await_args_list)
    record.assert_not_awaited()
    assert not tg.application.job_queue.jobs()
    assert not tg.errors


@pytest.mark.asyncio
async def test_manage_edit_cannot_replace_a_live_countdown(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    context = SimpleNamespace(user_data=tg.application.user_data[1])
    post = {"slug": "post", "title": "Original", "body": "Original", "published_at": None}
    text, markup = build_manage_post_view(post, "post", context)
    edit, delete = (button.callback_data for button in markup.inline_keyboard[0])
    target = handler_delete.DeleteTarget("key", "post", handler_state.post_fingerprint(post))
    monkeypatch.setattr(handler_delete, "_read_delete_target", AsyncMock(return_value=(target, None)))
    edit_read = AsyncMock(return_value=(httpx.Response(200), post))
    monkeypatch.setattr(handler_posts, "api_call", edit_read)
    await tg.message("/update")
    manage = {**tg.sent_messages[-1], "text": text}

    await tg.tap(delete, from_message=manage)
    undo = callback(tg.edits, "undodel")
    (job,) = tg.application.job_queue.jobs()
    edits = tg.edits.await_count
    await tg.tap(edit, from_message=manage)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["DELETE_COUNTDOWN_ACTIVE"]
    assert tg.edits.await_count == edits
    edit_read.assert_not_awaited()
    assert tg.application.job_queue.jobs() == (job,)

    await tg.tap(undo, from_message=manage)
    assert tg.edits.await_args.kwargs["text"] == MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="post")
    assert not tg.application.job_queue.jobs()
    await tg.tap(edit, from_message=manage)
    edit_read.assert_awaited_once()
    assert not tg.errors


@pytest.mark.asyncio
async def test_replacement_retires_the_old_countdown_message(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    await tg.message("/delete post")
    first_message = tg.sent_messages[-1]
    old_undo = callback(tg.edits, "undodel")
    (first_job,) = tg.application.job_queue.jobs()
    await tg.message("/delete post")
    second_message = tg.sent_messages[-1]
    (second_job,) = tg.application.job_queue.jobs()
    assert second_job is not first_job
    retired = tg.edits.await_args.kwargs
    assert retired["message_id"] == first_message["message_id"]
    assert retired["text"] == MESSAGES["DELETE_COUNTDOWN_REPLACED"]
    assert retired["reply_markup"] is None

    await tg.tap(old_undo, from_message=first_message)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["TOO_LATE_UNDO"]
    assert tg.application.job_queue.jobs() == (second_job,)
    delete = AsyncMock()
    monkeypatch.setattr(handler_delete, "api_call", delete)
    await tg.due_delete_job(first_job).run(tg.application)
    undo = second_job.data["undo_callback"]
    await tg.tap(undo, from_message=second_message)
    await tg.tap(undo, from_message=second_message)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["TOO_LATE_UNDO"]
    await tg.due_delete_job(second_job).run(tg.application)
    delete.assert_not_awaited()
    assert not tg.application.job_queue.jobs()
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("original_state", ["pending", "pending_lost_confirmation_ack", "verifying", "started"])
async def test_undo_on_replacement_during_handoff(telegram_chat, monkeypatch, original_state):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    await tg.message("/delete post")
    first_message = tg.sent_messages[-1]
    cancelled = MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="post")
    (original,) = tg.application.job_queue.jobs()
    shown, acknowledge, advanced, finish = (asyncio.Event() for _ in range(4))

    async def hold_countdown(**kwargs):
        if kwargs["text"].startswith("🗑️ Deleting"):
            shown.set()
            await acknowledge.wait()
        if original_state == "pending_lost_confirmation_ack" and (
            kwargs["text"] == cancelled and kwargs["message_id"] == first_message["message_id"]
        ):
            raise NetworkError("Telegram applied the original countdown edit but lost the acknowledgement")

    async def verify_target(api_key, slug):
        advanced.set()
        await finish.wait()
        return handler_delete.DeleteTarget(api_key, slug, "a" * 64), None

    async def delete_post(*args, **kwargs):
        advanced.set()
        await finish.wait()
        return httpx.Response(204), None

    delete_api = AsyncMock(side_effect=delete_post)
    monkeypatch.setattr(handler_delete, "api_call", delete_api)
    tg.edits.side_effect = hold_countdown
    handoff = asyncio.create_task(tg.message("/delete post"))
    executing = None
    try:
        await asyncio.wait_for(shown.wait(), 2)
        second_message = tg.sent_messages[-1]
        undo = callback(tg.edits, "undodel")
        if original_state in ("verifying", "started"):
            if original_state == "verifying":
                monkeypatch.setattr(handler_delete, "_read_delete_target", verify_target)
            original.schedule_removal()
            executing = asyncio.create_task(tg.due_delete_job(original).run(tg.application))
            await asyncio.wait_for(advanced.wait(), 2)
        await asyncio.wait_for(tg.tap(undo, from_message=second_message), 2)
        if original_state == "started":
            assert tg.answers.await_args.kwargs["text"] == MESSAGES["TOO_LATE_UNDO"]
        else:
            assert original not in tg.application.job_queue.jobs()
            assert {call.kwargs["message_id"] for call in tg.edits.await_args_list if call.kwargs["text"] == cancelled} == {
                first_message["message_id"], second_message["message_id"],
            }
    finally:
        acknowledge.set()
        finish.set()
        await handoff
        if executing is not None:
            await executing

    assert not tg.application.job_queue.jobs()
    if original_state == "started":
        delete_api.assert_awaited_once_with("DELETE", "key", slug="post", retry=False)
        assert any(call.kwargs["text"] == MESSAGES["DELETE_ALREADY_STARTED"].format(slug="post")
                   for call in tg.edits.await_args_list)
        assert all(call.kwargs["text"] != MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="post")
                   for call in tg.edits.await_args_list)
    else:
        if executing is None:
            await tg.due_delete_job(original).run(tg.application)
        delete_api.assert_not_awaited()
        assert not any(message["text"] == cancelled for message in tg.sent_messages)
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["edit_ack", "save", "lost_edit_ack", "lost_confirmation_ack"])
async def test_original_undo_stops_unarmed_replacement(telegram_chat, monkeypatch, phase):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    delete_api = AsyncMock()
    monkeypatch.setattr(handler_delete, "api_call", delete_api)
    await tg.message("/delete post")
    original_message = tg.sent_messages[-1]
    original_undo = callback(tg.edits, "undodel")
    (original_job,) = tg.application.job_queue.jobs()
    ready, resume, acknowledged = (asyncio.Event() for _ in range(3))
    cancelled = MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="post")

    async def edit_replacement(**kwargs):
        if phase != "save" and kwargs["text"].startswith("🗑️ Deleting"):
            ready.set()
            await resume.wait()
            if phase == "lost_edit_ack":
                raise NetworkError("countdown edit acknowledgement lost")
        if kwargs["text"] == cancelled and kwargs["message_id"] == original_message["message_id"]:
            acknowledged.set()
        if phase == "lost_confirmation_ack" and (
            kwargs["text"] == cancelled and kwargs["message_id"] != original_message["message_id"]
        ):
            raise NetworkError("Telegram applied the replacement edit but lost the acknowledgement")

    async def save_replacement(*, updated_retry):
        if not ready.is_set():
            ready.set()
            await resume.wait()
        await storage.save_users_data(updated_retry=updated_retry)

    tg.edits.side_effect = edit_replacement
    if phase == "save":
        monkeypatch.setattr(handler_state, "save_users_data", save_replacement)
    handoff = asyncio.create_task(tg.message("/delete post"))
    undo = None
    try:
        await asyncio.wait_for(ready.wait(), 2)
        replacement_message = tg.sent_messages[-1]
        undo = asyncio.create_task(tg.tap(original_undo, from_message=original_message))
        await asyncio.wait_for(acknowledged.wait(), 2)
        assert not tg.application.job_queue.jobs()
        assert all(call.kwargs["message_id"] != replacement_message["message_id"]
                   for call in tg.edits.await_args_list if call.kwargs["text"] == cancelled)
    finally:
        resume.set()
        await handoff
        if undo is not None:
            await undo

    assert not tg.application.job_queue.jobs()
    await tg.due_delete_job(original_job).run(tg.application)
    delete_api.assert_not_awaited()
    assert {call.kwargs["message_id"] for call in tg.edits.await_args_list if call.kwargs["text"] == cancelled} == {
        original_message["message_id"], replacement_message["message_id"],
    }
    assert not any(message["text"] == cancelled for message in tg.sent_messages)
    await storage.load_users_data()
    assert users_data[1].last_action == {}
    if phase == "lost_edit_ack":
        (error,) = tg.errors
        assert isinstance(error, NetworkError)
    else:
        assert not tg.errors


@pytest.mark.asyncio
async def test_replaced_countdown_is_retired_after_telegram_cooldown(telegram_chat):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    await tg.message("/delete post")
    original_message = tg.sent_messages[-1]
    (original_job,) = tg.application.job_queue.jobs()
    terminal_text = MESSAGES["DELETE_COUNTDOWN_REPLACED"]
    allowed_at = 0.0
    terminal_edits = 0

    async def limit_terminal_edit(**kwargs):
        nonlocal allowed_at, terminal_edits
        if kwargs["text"] == terminal_text:
            terminal_edits += 1
            now = asyncio.get_running_loop().time()
            if terminal_edits == 1:
                allowed_at = now + 1
                raise RetryAfter(1)
            assert now >= allowed_at
            assert kwargs["message_id"] == original_message["message_id"]
            assert kwargs["reply_markup"] is None

    tg.edits.side_effect = limit_terminal_edit
    await tg.message("/delete post")
    assert original_job not in tg.application.job_queue.jobs()
    assert terminal_edits == 1
    await run_scheduled_notification(tg.application, "delete-result")
    assert terminal_edits == 2
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_outcome", [
    "refused", "deferred_lost_ack", "extended_cooldown", "pool_timeout", "same_content",
])
async def test_undo_confirms_cancellation_after_an_edit_error(telegram_chat, monkeypatch, edit_outcome):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    delete = AsyncMock(return_value=(httpx.Response(204), None))
    monkeypatch.setattr(handler_delete, "api_call", delete)
    await tg.message("/delete post")
    countdown = tg.sent_messages[-1]
    undo = callback(tg.edits, "undodel")
    (job,) = tg.application.job_queue.jobs()
    cancelled = MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="post")
    tg.edits.reset_mock()
    send_message = tg.replies.side_effect
    retry_at = None
    edit_retry_at = None
    applied = []
    fallback_delivered = asyncio.Event()

    async def fail_edit(**kwargs):
        nonlocal edit_retry_at
        assert kwargs["text"] == cancelled and kwargs["message_id"] == countdown["message_id"]
        if edit_outcome in ("deferred_lost_ack", "extended_cooldown"):
            now = asyncio.get_running_loop().time()
            if edit_retry_at is None:
                edit_retry_at = now + 1
                raise RetryAfter(1)
            assert now >= edit_retry_at
            if edit_outcome == "extended_cooldown":
                edit_retry_at = now + 1
                raise RetryAfter(1)
        if edit_outcome == "pool_timeout":
            await telegram_pre_send_failure()
        if edit_outcome == "same_content":
            raise BadRequest("Message is not modified: specified new message content is identical")
        if edit_outcome == "deferred_lost_ack":
            applied.append(kwargs["message_id"])
            raise NetworkError("Telegram applied the edit but the acknowledgement was lost")
        raise BadRequest("Message to edit not found")

    async def limit_fallback(*args, **kwargs):
        nonlocal retry_at
        now = asyncio.get_running_loop().time()
        if edit_outcome == "extended_cooldown":
            assert now >= edit_retry_at
        if retry_at is None:
            retry_at = now + 1
            raise RetryAfter(1)
        assert now >= retry_at
        message = await send_message(*args, **kwargs)
        fallback_delivered.set()
        return message

    tg.edits.side_effect = fail_edit
    deferred_send = edit_outcome == "extended_cooldown"
    if deferred_send:
        tg.replies.side_effect = limit_fallback
    await tg.tap(undo, from_message=countdown)
    if deferred_send or edit_outcome == "deferred_lost_ack":
        assert tg.application.user_data[1]["delete_countdowns"]
        await run_scheduled_notification(
            tg.application, "delete-result", delivered=fallback_delivered if deferred_send else None,
        )
    if deferred_send:
        assert sum(call.kwargs["text"] == cancelled for call in tg.replies.await_args_list) == 2
    repeated_edit = edit_outcome in ("pool_timeout", "deferred_lost_ack", "extended_cooldown")
    assert tg.edits.await_count == (2 if repeated_edit else 1)
    if edit_outcome == "deferred_lost_ack":
        assert applied == [countdown["message_id"]]
    expected = 0 if edit_outcome in ("same_content", "deferred_lost_ack") else 1
    assert sum(message["text"] == cancelled for message in tg.sent_messages) == expected
    assert not tg.application.job_queue.jobs()
    assert not tg.application.user_data[1]["delete_countdowns"]
    await tg.due_delete_job(job).run(tg.application)
    delete.assert_not_awaited()
    await tg.tap(undo, from_message=countdown)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["TOO_LATE_UNDO"]
    assert sum(message["text"] == cancelled for message in tg.sent_messages) == expected
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_ack, retry_saving", [(False, False), (True, False), (True, True)])
async def test_result_retry_can_run_before_edit_acknowledgement(telegram_chat, monkeypatch, lost_ack, retry_saving):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    monkeypatch.setattr(handler_delete, "api_call", AsyncMock(return_value=(httpx.Response(403), None)))
    shown, acknowledge = asyncio.Event(), asyncio.Event()

    async def hold_result(**kwargs):
        if kwargs["text"].startswith(MESSAGES["FAILED_DELETE_POST_FMT"].format(slug="post")):
            shown.set()
            await acknowledge.wait()
            if lost_ack:
                raise NetworkError("result acknowledgement lost")

    tg.edits.side_effect = hold_result
    await tg.message("/delete post")
    message = tg.sent_messages[-1]
    sent_count = len(tg.sent_messages)
    (job,) = tg.application.job_queue.jobs()
    job.schedule_removal()
    first_result = asyncio.create_task(tg.due_delete_job(job).run(tg.application))
    try:
        await asyncio.wait_for(shown.wait(), 2)
        retry = callback(tg.edits, "retry")
        if retry_saving:
            saving, commit = asyncio.Event(), asyncio.Event()

            async def hold_retry_save(*, updated_retry):
                saving.set()
                await commit.wait()
                await storage.save_users_data(updated_retry=updated_retry)

            monkeypatch.setattr(handler_state, "save_users_data", hold_retry_save)
            retry_task = asyncio.create_task(tg.tap(retry, from_message=message))
            try:
                await asyncio.wait_for(saving.wait(), 2)
                acknowledge.set()
                await asyncio.sleep(0)
                assert not first_result.done()
                assert len(tg.sent_messages) == sent_count
            finally:
                commit.set()
                await retry_task
        else:
            await tg.tap(retry, from_message=message)
        (new_job,) = tg.application.job_queue.jobs()
        assert new_job is not job
    finally:
        acknowledge.set()
        await first_result
    assert len(tg.sent_messages) == sent_count

    await tg.tap("delete:old-control", from_message=message)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["DELETE_COUNTDOWN_ACTIVE"]
    await tg.tap(new_job.data["undo_callback"], from_message=message)
    assert not tg.application.job_queue.jobs()
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("rate_limited", [
    "superseded", "missed_deadline", "edit_then_fallback", "clock_backward",
])
async def test_delete_result_respects_telegram_cooldown(telegram_chat, monkeypatch, rate_limited):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    monkeypatch.setattr(handler_delete, "api_call", AsyncMock(return_value=(httpx.Response(403), None)))
    await tg.message("/delete first")
    countdown = tg.sent_messages[-1]
    (first,) = tg.application.job_queue.jobs()
    first.schedule_removal()
    result = MESSAGES["FAILED_DELETE_POST_FMT"].format(slug="first")
    send_message = tg.replies.side_effect
    allowed_at = 0.0
    edit_attempts = []
    send_attempts = []
    delivered = asyncio.Event()

    async def limit_edit(**kwargs):
        nonlocal allowed_at
        if kwargs["text"].startswith(result):
            now = asyncio.get_running_loop().time()
            edit_attempts.append(now)
            if len(edit_attempts) == 1:
                allowed_at = now + 1
                raise RetryAfter(1)
            assert now >= allowed_at
            if rate_limited == "edit_then_fallback":
                raise BadRequest("message was removed during cooldown")
            delivered.set()

    async def limit_fallback(*args, **kwargs):
        nonlocal allowed_at
        if kwargs["text"].startswith(result):
            now = asyncio.get_running_loop().time()
            send_attempts.append(now)
            assert rate_limited == "edit_then_fallback"
            if len(send_attempts) == 1:
                allowed_at = now + 1
                raise RetryAfter(1)
            assert now >= allowed_at
        message = await send_message(*args, **kwargs)
        if kwargs["text"].startswith(result):
            delivered.set()
        return message

    tg.edits.side_effect = limit_edit
    tg.replies.side_effect = limit_fallback
    await tg.due_delete_job(first).run(tg.application)
    assert len(edit_attempts) == 1
    assert not send_attempts
    await tg.tap("delete:older-control", from_message=countdown)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["DELETE_COUNTDOWN_ACTIVE"]
    if rate_limited == "superseded":
        await tg.message("/delete second")
    with monkeypatch.context() as clock:
        if rate_limited == "clock_backward":
            step_scheduler_clock(clock, timedelta(hours=-1))
        await run_scheduled_notification(
            tg.application, "delete-result", miss_deadline=rate_limited == "missed_deadline", delivered=delivered
        )

    if rate_limited == "edit_then_fallback":
        assert len(edit_attempts) == len(send_attempts) == 2
    if rate_limited == "clock_backward":
        assert len(edit_attempts) == 2 and edit_attempts[-1] >= allowed_at
    output = tg.replies if rate_limited == "edit_then_fallback" else tg.edits
    assert "HTTP 403" in output.await_args.kwargs["text"]
    if rate_limited == "superseded":
        assert output.await_args.kwargs["reply_markup"] is None
    else:
        retry = callback(output, "retry")
        assert retry == f"retry:delete:{first.data['retry_id']}"
        await tg.tap(retry, from_message=tg.sent_messages[-1])
        (retried,) = tg.application.job_queue.jobs()
        assert retried.data["slug"] == "first"
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("missed_deadline", [False, True])
async def test_delete_job_finishes_or_expires_after_scheduler_stall(telegram_chat, monkeypatch, missed_deadline):
    tg = telegram_chat
    previous = {
        "type": "delete", "slug": "earlier", "retry_id": "previous", "fingerprint": "a" * 64, "rejected": True,
    }
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False}, last_action=previous)
    target = handler_delete.DeleteTarget("key", "post", "a" * 64)
    verify = AsyncMock(return_value=(target, None))
    delete = AsyncMock(return_value=(httpx.Response(204), None))
    monkeypatch.setattr(handler_delete, "DELETE_GRACE_SEC", 1)
    monkeypatch.setattr(handler_delete, "_read_delete_target", verify)
    monkeypatch.setattr(handler_delete, "api_call", delete)
    result_key = "DELETE_COUNTDOWN_EXPIRED" if missed_deadline else "POST_DELETED"
    result = MESSAGES[result_key].format(slug="post")
    complete = asyncio.Event()

    async def record_result(**kwargs):
        if kwargs["text"] == result:
            complete.set()

    tg.edits.side_effect = record_result
    await tg.message("/delete post")
    countdown = tg.sent_messages[-1]
    undo = callback(tg.edits, "undodel")
    tg.application.user_data[1][K_POSTS_CACHE] = {"posts": ["post"]}
    await tg.application.start()
    try:
        if missed_deadline:
            tg.application.job_queue.scheduler.pause()
            await asyncio.sleep(1 + handler_delete.DELETE_START_TOLERANCE_SEC + 0.2)
            tg.application.job_queue.scheduler.resume()
        await asyncio.wait_for(complete.wait(), 2)
    finally:
        await tg.application.stop()

    assert tg.edits.await_args.kwargs["message_id"] == countdown["message_id"]
    assert tg.edits.await_args.kwargs["reply_markup"] is None
    assert not tg.application.job_queue.jobs()
    assert not tg.application.user_data[1]["pending_deletes"]
    assert not tg.application.user_data[1]["delete_countdowns"]
    if missed_deadline:
        verify.assert_awaited_once_with("key", "post")
        delete.assert_not_awaited()
    else:
        assert verify.await_count == 2
        delete.assert_awaited_once_with("DELETE", "key", slug="post", retry=False)
        assert K_POSTS_CACHE not in tg.application.user_data[1]
    await storage.load_users_data()
    assert users_data[1].last_action == (previous if missed_deadline else {})
    await tg.tap(undo, from_message=countdown)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["TOO_LATE_UNDO"]
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("past_cutoff", [False, True])
async def test_delete_checks_deadline_after_a_failed_replacement_save(telegram_chat, monkeypatch, past_cutoff):
    tg = telegram_chat
    previous = {"type": "delete", "slug": "earlier", "retry_id": "previous", "fingerprint": "a" * 64, "rejected": True}
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False}, last_action=previous)
    target = handler_delete.DeleteTarget("key", "post", "a" * 64)
    verify = AsyncMock(return_value=(target, None))
    delete = AsyncMock(return_value=(httpx.Response(403), None))
    monkeypatch.setattr(handler_delete, "DELETE_GRACE_SEC", 1)
    monkeypatch.setattr(handler_delete, "_read_delete_target", verify)
    monkeypatch.setattr(handler_delete, "api_call", delete)
    loop = asyncio.get_running_loop()
    saving, refuse_save, job_started, job_finished = (asyncio.Event() for _ in range(4))
    run_delete = handler_delete.execute_delete_job

    async def observe_job(context):
        job_started.set()
        try:
            await run_delete(context)
        finally:
            job_finished.set()

    async def fail_replacement_save(*, updated_retry):
        if updated_retry[1]["slug"] == "post" and updated_retry[1]["retry_id"] != original.data["retry_id"]:
            saving.set()
            await refuse_save.wait()
            raise OSError("replacement save failed")
        await storage.save_users_data(updated_retry=updated_retry)

    monkeypatch.setattr(handler_delete, "execute_delete_job", observe_job)
    await tg.application.start()
    try:
        await tg.message("/delete post")
        original_message = tg.sent_messages[-1]
        (original,) = tg.application.job_queue.jobs()
        cutoff = original.data["ready_at"] + handler_delete.DELETE_START_TOLERANCE_SEC
        monkeypatch.setattr(handler_state, "save_users_data", fail_replacement_save)
        replacement = asyncio.create_task(tg.message("/delete post"))
        try:
            await asyncio.wait_for(saving.wait(), 2)
            await asyncio.wait_for(job_started.wait(), 2)
            assert loop.time() < cutoff
            assert not job_finished.is_set()
            if past_cutoff:
                await asyncio.sleep(max(0, cutoff - loop.time()) + 0.05)
        finally:
            refuse_save.set()
            await replacement
        await asyncio.wait_for(job_finished.wait(), 2)
    finally:
        await tg.application.stop()

    edits = {call.kwargs["message_id"]: call.kwargs for call in tg.edits.await_args_list}
    result = edits[original_message["message_id"]]
    failed_replacement = edits[tg.sent_messages[-1]["message_id"]]
    assert failed_replacement["text"] == MESSAGES["DELETE_NOT_QUEUED"].format(slug="post")
    assert failed_replacement["reply_markup"] is None
    assert not tg.application.job_queue.jobs()
    assert not tg.application.user_data[1]["pending_deletes"]
    assert not tg.application.user_data[1]["delete_countdowns"]
    await storage.load_users_data()
    if past_cutoff:
        assert verify.await_count == 2
        delete.assert_not_awaited()
        assert result["text"] == MESSAGES["DELETE_COUNTDOWN_EXPIRED"].format(slug="post")
        assert result["reply_markup"] is None
        assert users_data[1].last_action == previous
    else:
        assert verify.await_count == 3
        delete.assert_awaited_once_with("DELETE", "key", slug="post", retry=False)
        retry_id = original.data["retry_id"]
        assert result["reply_markup"].inline_keyboard[0][0].callback_data == f"retry:delete:{retry_id}"
        assert users_data[1].last_action["retry_id"] == retry_id
    (error,) = tg.errors
    assert isinstance(error, handler_state.RetryStateSaveError)


@pytest.mark.asyncio
async def test_forward_wall_clock_step_cannot_shorten_delete_undo_window(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    delete = AsyncMock(return_value=(httpx.Response(204), None))
    monkeypatch.setattr(handler_delete, "api_call", delete)

    await tg.application.start()
    try:
        await tg.message("/delete post")
        countdown = tg.sent_messages[-1]
        undo = callback(tg.edits, "undodel")
        (original,) = tg.application.job_queue.jobs()
        with monkeypatch.context() as clock:
            step_scheduler_clock(clock, timedelta(hours=1))
            tg.application.job_queue.scheduler.wakeup()
            await asyncio.sleep(0.05)
            assert tg.application.job_queue.jobs() == (original,)
            await tg.tap(undo, from_message=countdown)
        assert not tg.application.job_queue.jobs()
    finally:
        await tg.application.stop()
    delete.assert_not_awaited()
    assert tg.edits.await_args.kwargs["text"] == MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="post")
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["countdown", "undo", "scheduler_resume"])
async def test_backward_wall_clock_step_respects_delete_deadline(telegram_chat, monkeypatch, scenario):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    loop = asyncio.get_running_loop()
    finished = asyncio.Event()
    delete_times = []
    result = MESSAGES["POST_DELETED"].format(slug="post")

    async def record_delete(*args, **kwargs):
        delete_times.append(loop.time())
        return httpx.Response(204), None

    async def record_result(**kwargs):
        if kwargs["text"] == result:
            finished.set()

    monkeypatch.setattr(handler_delete, "DELETE_GRACE_SEC", 0.4)
    delete = AsyncMock(side_effect=record_delete)
    monkeypatch.setattr(handler_delete, "api_call", delete)
    tg.edits.side_effect = record_result
    await tg.application.start()
    try:
        await tg.message("/delete post")
        countdown = tg.sent_messages[-1]
        undo = callback(tg.edits, "undodel")
        (job,) = tg.application.job_queue.jobs()
        ready_at = job.data["ready_at"]
        scheduler = tg.application.job_queue.scheduler
        if scenario == "scheduler_resume":
            scheduler.pause()
            await asyncio.sleep(max(0, ready_at - loop.time()) + 0.05)
        with monkeypatch.context() as clock:
            step_scheduler_clock(clock, timedelta(hours=-1))
            if scenario == "scheduler_resume":
                scheduler.resume()
            else:
                scheduler.wakeup()
            if scenario == "undo":
                await tg.tap(undo, from_message=countdown)
                await asyncio.sleep(max(0, ready_at - loop.time()) + 0.05)
            else:
                await asyncio.wait_for(finished.wait(), 2)
        assert not tg.application.job_queue.jobs()
    finally:
        await tg.application.stop()

    if scenario == "undo":
        delete.assert_not_awaited()
        expected = MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="post")
    else:
        delete.assert_awaited_once_with("DELETE", "key", slug="post", retry=False)
        assert delete_times[0] >= ready_at
        expected = result
    assert tg.edits.await_args.kwargs["text"] == expected
    assert tg.edits.await_args.kwargs["message_id"] == countdown["message_id"]
    assert tg.edits.await_args.kwargs["reply_markup"] is None
    assert not tg.errors


@pytest.mark.asyncio
async def test_expired_retry_countdown_reissues_rejection_with_a_fresh_button(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    delete = AsyncMock(return_value=(httpx.Response(403), None))
    monkeypatch.setattr(handler_delete, "api_call", delete)
    await tg.message("/delete post")
    failure_message = tg.sent_messages[-1]
    (original,) = tg.application.job_queue.jobs()
    original.schedule_removal()
    await tg.due_delete_job(original).run(tg.application)
    old_retry = callback(tg.edits, "retry")
    rejected = users_data[1].last_action

    monkeypatch.setattr(handler_delete, "DELETE_GRACE_SEC", 1)
    await tg.tap(old_retry, from_message=failure_message)
    restored_notice = MESSAGES["DELETE_RETRY_RESTORED"].format(slug="post")
    delivered = asyncio.Event()
    send_message = tg.replies.side_effect

    async def track_notice(*args, **kwargs):
        message = await send_message(*args, **kwargs)
        if kwargs["text"] == restored_notice:
            delivered.set()
        return message

    tg.replies.side_effect = track_notice
    await run_scheduled_notification(tg.application, "execute_delete_job", miss_deadline=True, delivered=delivered)
    assert tg.edits.await_args.kwargs["text"] == MESSAGES["DELETE_COUNTDOWN_EXPIRED"].format(slug="post")
    delete.assert_awaited_once_with("DELETE", "key", slug="post", retry=False)
    fresh_retry = callback(tg.replies, "retry")
    assert fresh_retry != old_retry
    assert sum(message["text"] == restored_notice for message in tg.sent_messages) == 1

    await storage.load_users_data()
    restored = users_data[1].last_action
    assert restored == {**rejected, "retry_id": fresh_retry.rsplit(":", 1)[-1]}
    await tg.tap(old_retry, from_message=failure_message)
    assert tg.answers.await_args.kwargs["text"] == MESSAGES["INVALID_OR_STALE_ACTION"]
    await tg.tap(fresh_retry, from_message=tg.sent_messages[-1])
    (retried,) = tg.application.job_queue.jobs()
    assert retried.data["slug"] == "post"
    assert not tg.errors


@pytest.mark.asyncio
async def test_delete_fallback_omits_retry_superseded_by_another_countdown(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    monkeypatch.setattr(handler_delete, "api_call", AsyncMock(return_value=(httpx.Response(403), None)))
    shown, lose_ack = asyncio.Event(), asyncio.Event()

    async def hold_result(**kwargs):
        if kwargs["text"].startswith(MESSAGES["FAILED_DELETE_POST_FMT"].format(slug="first")):
            shown.set()
            await lose_ack.wait()
            raise NetworkError("result acknowledgement lost")

    tg.edits.side_effect = hold_result
    await tg.message("/delete first")
    (first,) = tg.application.job_queue.jobs()
    first.schedule_removal()
    result = asyncio.create_task(tg.due_delete_job(first).run(tg.application))
    try:
        await asyncio.wait_for(shown.wait(), 2)
        assert callback(tg.edits, "retry") == f"retry:delete:{first.data['retry_id']}"
        await tg.message("/delete second")
        second_message = tg.sent_messages[-1]
        second_undo = callback(tg.edits, "undodel")
        assert users_data[1].last_action["slug"] == "second"
    finally:
        lose_ack.set()
        await result

    fallback = tg.replies.await_args.kwargs
    assert "HTTP 403" in fallback["text"]
    assert fallback["reply_markup"] is None
    await tg.tap(second_undo, from_message=second_message)
    assert callback(tg.replies, "retry") == f"retry:delete:{first.data['retry_id']}"
    assert not tg.errors


async def reject_delete_during_second_countdown(tg, monkeypatch):
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    monkeypatch.setattr(handler_delete, "api_call", AsyncMock(return_value=(httpx.Response(403), None)))
    await tg.message("/delete first")
    (first,) = tg.application.job_queue.jobs()
    first.schedule_removal()
    await tg.message("/delete second")
    second_message = tg.sent_messages[-1]
    undo = callback(tg.edits, "undodel")
    await tg.due_delete_job(first).run(tg.application)
    assert tg.edits.await_args.kwargs["reply_markup"] is None
    return first, second_message, undo


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError])
async def test_delete_retry_survives_a_pre_send_failure_before_the_countdown(telegram_chat, monkeypatch, error_type):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    monkeypatch.setattr(handler_delete, "api_call", AsyncMock(return_value=(httpx.Response(403), None)))
    await tg.message("/delete first")
    failure_message = tg.sent_messages[-1]
    (first,) = tg.application.job_queue.jobs()
    first.schedule_removal()
    await tg.due_delete_job(first).run(tg.application)
    retry = callback(tg.edits, "retry")
    edit_count = tg.edits.await_count

    async def fail_countdown(**kwargs):
        await telegram_pre_send_failure(error_type)

    tg.edits.side_effect = fail_countdown
    await tg.tap(retry, from_message=failure_message)
    assert tg.edits.await_count == edit_count + 1
    assert not tg.application.job_queue.jobs()
    (error,) = tg.errors
    assert isinstance(error.__cause__, error_type)

    tg.edits.side_effect = None
    await storage.load_users_data()
    assert users_data[1].last_action["rejected"] is True
    await tg.tap(retry, from_message=failure_message)
    (job,) = tg.application.job_queue.jobs()
    assert job.data["slug"] == "first"


@pytest.mark.asyncio
@pytest.mark.parametrize("write_recovers", [False, True])
async def test_delete_rejection_requires_a_successful_save_before_offering_retry(telegram_chat, monkeypatch, write_recovers):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    delete_post = AsyncMock(return_value=(httpx.Response(403), None))
    monkeypatch.setattr(handler_delete, "api_call", delete_post)
    await tg.message("/delete first")
    failure_message = tg.sent_messages[-1]
    (first,) = tg.application.job_queue.jobs()
    first.schedule_removal()
    replace_file = storage.os.replace
    writes = 0

    def replace_users_file(source, destination):
        nonlocal writes
        writes += 1
        if writes == 1 or not write_recovers:
            raise OSError("could not save the definite rejection")
        return replace_file(source, destination)

    with monkeypatch.context() as io:
        io.setattr(storage.os, "replace", replace_users_file)
        await tg.due_delete_job(first).run(tg.application)
    assert writes == 2
    delete_post.assert_awaited_once_with("DELETE", "key", slug="first", retry=False)
    assert "HTTP 403" in tg.edits.await_args.kwargs["text"]
    assert not tg.application.job_queue.jobs()
    await storage.load_users_data()
    if write_recovers:
        retry = callback(tg.edits, "retry")
        assert retry == f"retry:delete:{first.data['retry_id']}"
        assert users_data[1].last_action["rejected"] is True
        await tg.tap(retry, from_message=failure_message)
        (job,) = tg.application.job_queue.jobs()
        assert job.data["slug"] == "first"
        await tg.tap(retry)
        assert tg.answers.await_args.kwargs["text"] == MESSAGES["INVALID_OR_STALE_ACTION"]
        assert tg.application.job_queue.jobs() == (job,)
    else:
        assert tg.edits.await_args.kwargs["reply_markup"] is None
        assert "rejected" not in users_data[1].last_action
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("next_countdown", [False, True])
async def test_undo_restores_a_rejection_received_during_a_later_countdown(telegram_chat, monkeypatch, next_countdown):
    tg = telegram_chat
    first, second_message, undo = await reject_delete_during_second_countdown(tg, monkeypatch)

    if next_countdown:
        undo_shown, undo_ack = asyncio.Event(), asyncio.Event()

        async def hold_second_undo(**kwargs):
            if kwargs["text"] == MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="second"):
                undo_shown.set()
                await undo_ack.wait()

        tg.edits.side_effect = hold_second_undo
        second_undo = asyncio.create_task(tg.tap(undo, from_message=second_message))
        try:
            await asyncio.wait_for(undo_shown.wait(), 2)
            context = SimpleNamespace(user_data=tg.application.user_data[1])
            async with handler_state.retry_state_lock(context):
                assert users_data[1].last_action["rejected"] is True
            await tg.message("/delete third")
            third_message = tg.sent_messages[-1]
            third_undo = callback(tg.edits, "undodel")
        finally:
            undo_ack.set()
            await second_undo
        assert not any(message["text"].startswith("You can retry") for message in tg.sent_messages)
        await tg.tap(third_undo, from_message=third_message)
    else:
        await tg.tap(undo, from_message=second_message)

    retry = callback(tg.replies, "retry")
    assert retry == f"retry:delete:{first.data['retry_id']}"
    retry_message = tg.sent_messages[-1]
    assert sum(message["text"] == retry_message["text"] for message in tg.sent_messages) == 1
    await storage.load_users_data()
    assert users_data[1].last_action["rejected"] is True
    await tg.tap(retry, from_message=retry_message)
    (job,) = tg.application.job_queue.jobs()
    assert job.data["slug"] == "first"
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback_fails_once", [False, True])
async def test_undo_reoffers_retry_after_publish_verification_aborts(telegram_chat, monkeypatch, rollback_fails_once):
    tg = telegram_chat
    first, second_message, undo = await reject_delete_during_second_countdown(tg, monkeypatch)
    context = SimpleNamespace(user_data=tg.application.user_data[1])
    post = {"slug": "other", "title": "Original", "body": "Original", "published_at": None}
    token = token_for_slug(context, "other", fingerprint=handler_state.post_fingerprint(post))
    undo_started, finish_undo, checking, finish_check = (asyncio.Event() for _ in range(4))

    async def hold_undo(**kwargs):
        if kwargs["text"] == MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="second"):
            undo_started.set()
            await finish_undo.wait()

    async def check_post(method, api_key, *, slug, retry, **kwargs):
        assert method == "GET"
        if "context" in kwargs:
            return httpx.Response(200), post
        checking.set()
        await finish_check.wait()
        return httpx.Response(200), {**post, "body": "Changed"}

    patch_post = AsyncMock()
    monkeypatch.setattr(handler_lists, "api_call", patch_post)
    monkeypatch.setattr(handler_state, "api_call", check_post)
    tg.edits.side_effect = hold_undo
    replace_file = storage.os.replace
    writes = 0

    def replace_users_file(source, destination):
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError("transient Publish rollback failure")
        return replace_file(source, destination)

    cancelling = asyncio.create_task(tg.tap(undo, from_message=second_message))
    try:
        await asyncio.wait_for(undo_started.wait(), 2)
        async with handler_state.retry_state_lock(context):
            assert users_data[1].last_action["rejected"] is True
        if rollback_fails_once:
            monkeypatch.setattr(storage.os, "replace", replace_users_file)
        publishing = asyncio.create_task(tg.tap(f"togglepub:publish:{token}"))
        try:
            await asyncio.wait_for(checking.wait(), 2)
            finish_undo.set()
            completed, _ = await asyncio.wait({cancelling}, timeout=0.02)
            assert not completed
        finally:
            finish_check.set()
            await publishing
    finally:
        finish_undo.set()
        await cancelling

    patch_post.assert_not_awaited()
    assert tg.edits.await_args.kwargs["text"] == MESSAGES["POST_ACTION_STALE"]
    retry = callback(tg.replies, "retry")
    assert retry == f"retry:delete:{first.data['retry_id']}"
    if rollback_fails_once:
        assert writes == 3
    await storage.load_users_data()
    await tg.tap(retry, from_message=tg.sent_messages[-1])
    (job,) = tg.application.job_queue.jobs()
    assert job.data["slug"] == "first"
    assert not tg.errors


@pytest.mark.asyncio
async def test_armed_undo_replays_a_failed_rollback_after_a_previous_rejection(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    monkeypatch.setattr(handler_delete, "api_call", AsyncMock(return_value=(httpx.Response(403), None)))
    await tg.message("/delete first")
    failure = tg.sent_messages[-1]
    (first,) = tg.application.job_queue.jobs()
    first.schedule_removal()
    await tg.due_delete_job(first).run(tg.application)
    retry = callback(tg.edits, "retry")
    await tg.message("/delete second")
    countdown = tg.sent_messages[-1]
    replace_file = storage.os.replace
    writes = 0

    def replace_users_file(source, destination):
        nonlocal writes
        writes += 1
        if writes == 1:
            raise OSError("transient Undo rollback failure")
        return replace_file(source, destination)

    monkeypatch.setattr(storage.os, "replace", replace_users_file)
    await tg.tap(callback(tg.edits, "undodel"), from_message=countdown)
    assert not tg.application.job_queue.jobs()
    assert writes == 2
    await storage.load_users_data()
    await tg.tap(retry, from_message=failure)
    (job,) = tg.application.job_queue.jobs()
    assert job.data["slug"] == "first"
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["undo", "expiry"])
async def test_restored_retry_shares_the_result_cooldown(telegram_chat, monkeypatch, trigger):
    tg = telegram_chat
    old_retry = None
    if trigger == "undo":
        _, countdown, control = await reject_delete_during_second_countdown(tg, monkeypatch)
        terminal = MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="second")
    else:
        users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
        monkeypatch.setattr(handler_delete, "api_call", AsyncMock(return_value=(httpx.Response(403), None)))
        await tg.message("/delete first")
        countdown = tg.sent_messages[-1]
        (job,) = tg.application.job_queue.jobs()
        job.schedule_removal()
        await tg.due_delete_job(job).run(tg.application)
        old_retry = control = callback(tg.edits, "retry")
        terminal = MESSAGES["DELETE_COUNTDOWN_EXPIRED"].format(slug="first")

    loop = asyncio.get_running_loop()
    notice = MESSAGES["DELETE_RETRY_RESTORED"].format(slug="first")
    allowed_at = 0.0
    initial_deadline = 0.0
    notice_attempts = []
    result_delivered, notice_delivered = asyncio.Event(), asyncio.Event()
    send_message = tg.replies.side_effect

    async def edit_result(**kwargs):
        nonlocal allowed_at, initial_deadline
        if kwargs["text"] != terminal:
            return
        now = loop.time()
        if not initial_deadline:
            initial_deadline = allowed_at = now + 1
            raise RetryAfter(1)
        if now < allowed_at:
            raise RetryAfter(1)
        allowed_at = now + 1
        result_delivered.set()

    async def send_with_cooldown(*args, **kwargs):
        nonlocal allowed_at
        now = loop.time()
        text = kwargs["text"]
        if text == notice:
            notice_attempts.append(now)
        if text in (notice, terminal) and now < allowed_at:
            if now < initial_deadline:
                await asyncio.sleep(0.08)
            raise RetryAfter(1)
        message = await send_message(*args, **kwargs)
        if text == notice:
            allowed_at = now + 1
            notice_delivered.set()
        if text == terminal:
            result_delivered.set()
        return message

    tg.edits.side_effect = edit_result
    tg.replies.side_effect = send_with_cooldown
    await tg.application.start()
    try:
        if trigger == "expiry":
            scheduler = tg.application.job_queue.scheduler
            scheduler.pause()
            monkeypatch.setattr(handler_delete, "DELETE_GRACE_SEC", 0.25)
            await tg.tap(control, from_message=countdown)
            await asyncio.sleep(0.25 + handler_delete.DELETE_START_TOLERANCE_SEC + 0.1)
            scheduler.resume()
        else:
            await tg.tap(control, from_message=countdown)
        async with asyncio.timeout(5):
            await notice_delivered.wait()
            await result_delivered.wait()
    finally:
        await tg.application.stop()

    assert 1 <= len(notice_attempts) <= 2
    assert notice_attempts[0] >= initial_deadline
    (retry_message,) = [message for message in tg.sent_messages if message["text"] == notice]
    retry_markup = next(call.kwargs["reply_markup"] for call in tg.replies.await_args_list if call.kwargs["text"] == notice)
    retry = retry_markup.inline_keyboard[0][0].callback_data
    assert not tg.application.job_queue.jobs()
    handler_delete.api_call.assert_awaited_once_with("DELETE", "key", slug="first", retry=False)
    await storage.load_users_data()
    if old_retry is not None:
        await tg.tap(old_retry, from_message=countdown)
        assert tg.answers.await_args.kwargs["text"] == MESSAGES["INVALID_OR_STALE_ACTION"]
    await tg.tap(retry, from_message=retry_message)
    (retried,) = tg.application.job_queue.jobs()
    assert retried.data["slug"] == "first"
    assert not tg.errors


@pytest.mark.asyncio
async def test_restored_retry_follows_both_deferred_replacement_corrections(telegram_chat, monkeypatch):
    tg = telegram_chat
    _, original, _ = await reject_delete_during_second_countdown(tg, monkeypatch)
    terminal = MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="second")
    notice = MESSAGES["DELETE_RETRY_RESTORED"].format(slug="first")
    shown, acknowledged, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    allowed_at = 0.0
    first_edit = True
    notice_attempts = 0
    successful = []
    send_message = tg.replies.side_effect

    async def edit_with_limit(**kwargs):
        nonlocal allowed_at, first_edit
        if kwargs["text"].startswith("🗑️ Deleting"):
            shown.set()
            await acknowledged.wait()
        if kwargs["text"] != terminal:
            return
        now = loop.time()
        if first_edit:
            first_edit = False
            allowed_at = now + 1
            raise RetryAfter(1)
        if now < allowed_at:
            await asyncio.sleep(0.06)
            raise RetryAfter(1)
        allowed_at = now + 1
        successful.append(kwargs["message_id"])
        if len(successful) == 3:
            delivered.set()

    async def send_with_limit(*args, **kwargs):
        nonlocal allowed_at, notice_attempts
        if kwargs["text"] == notice:
            notice_attempts += 1
            await asyncio.sleep(0.035)
            now = loop.time()
            if now < allowed_at:
                await asyncio.sleep(0.05)
                raise RetryAfter(1)
            allowed_at = now + 1
            successful.append(notice)
        message = await send_message(*args, **kwargs)
        if len(successful) == 3:
            delivered.set()
        return message

    tg.edits.side_effect = edit_with_limit
    tg.replies.side_effect = send_with_limit
    await tg.application.start()
    try:
        handoff = asyncio.create_task(tg.message("/delete second"))
        try:
            await asyncio.wait_for(shown.wait(), 2)
            replacement = tg.sent_messages[-1]
            await tg.tap(callback(tg.edits, "undodel"), from_message=replacement)
        finally:
            acknowledged.set()
            await handoff
        await asyncio.wait_for(delivered.wait(), 6)
    finally:
        await tg.application.stop()

    assert successful == [replacement["message_id"], original["message_id"], notice]
    assert notice_attempts == 2
    (retry_message,) = [message for message in tg.sent_messages if message["text"] == notice]
    handler_delete.api_call.assert_awaited_once_with("DELETE", "key", slug="first", retry=False)
    assert not tg.application.job_queue.jobs()
    assert not tg.application.user_data[1]["delete_countdowns"]
    await storage.load_users_data()
    await tg.tap(callback(tg.replies, "retry"), from_message=retry_message)
    (retried,) = tg.application.job_queue.jobs()
    assert retried.data["slug"] == "first"
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("send_failure", [
    "pool_timeout", "rate_limit", "rate_limit_missed_deadline", "rate_limit_clock_backward", "lost_ack",
])
async def test_one_undo_delivers_restored_retry_after_a_send_failure(telegram_chat, monkeypatch, send_failure):
    tg = telegram_chat
    first, second_message, undo = await reject_delete_during_second_countdown(tg, monkeypatch)
    notice = MESSAGES["DELETE_RETRY_RESTORED"].format(slug="first")
    send_message = tg.replies.side_effect
    attempts = 0
    next_allowed_send = 0.0

    async def first_notice_fails(*args, **kwargs):
        nonlocal attempts, next_allowed_send
        if kwargs["text"] == notice:
            attempts += 1
            if attempts == 1:
                if send_failure == "pool_timeout":
                    await telegram_pre_send_failure()
                if send_failure.startswith("rate_limit"):
                    next_allowed_send = asyncio.get_running_loop().time() + 1
                    raise RetryAfter(1)
                await send_message(*args, **kwargs)
                raise NetworkError("acknowledgement lost after delivery")
            assert asyncio.get_running_loop().time() >= next_allowed_send
        return await send_message(*args, **kwargs)

    tg.replies.side_effect = first_notice_fails
    await tg.tap(undo, from_message=second_message)
    if send_failure.startswith("rate_limit"):
        assert attempts == 1
        with monkeypatch.context() as clock:
            if send_failure == "rate_limit_clock_backward":
                step_scheduler_clock(clock, timedelta(hours=-1))
            await run_scheduled_notification(
                tg.application, "delete-retry-notice", miss_deadline=send_failure == "rate_limit_missed_deadline"
            )
    assert attempts == (1 if send_failure == "lost_ack" else 2)
    assert sum(message["text"] == notice for message in tg.sent_messages) == 1
    assert callback(tg.replies, "retry") == f"retry:delete:{first.data['retry_id']}"
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("send_failure", ["bad_request", "pool_timeout", "rate_limit", "rate_limit_superseded"])
async def test_overlapping_undo_reoffers_retry_after_definite_send_failure(telegram_chat, monkeypatch, send_failure):
    tg = telegram_chat
    first, second_message, undo = await reject_delete_during_second_countdown(tg, monkeypatch)
    notice = MESSAGES["DELETE_RETRY_RESTORED"].format(slug="first")
    sending, refuse_send, rate_limited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    send_message = tg.replies.side_effect
    next_allowed_send = 0.0

    async def refuse_first_notice(*args, **kwargs):
        nonlocal next_allowed_send
        if kwargs["text"] == notice:
            if not sending.is_set():
                sending.set()
                await refuse_send.wait()
                if send_failure.startswith("rate_limit"):
                    next_allowed_send = asyncio.get_running_loop().time() + 1
                    rate_limited.set()
                    raise RetryAfter(1)
                if send_failure == "pool_timeout":
                    await telegram_pre_send_failure()
                raise BadRequest("simulated refusal before delivery")
            assert asyncio.get_running_loop().time() >= next_allowed_send
        return await send_message(*args, **kwargs)

    tg.replies.side_effect = refuse_first_notice
    second_undo = asyncio.create_task(tg.tap(undo, from_message=second_message))
    try:
        await asyncio.wait_for(sending.wait(), 2)
        await tg.message("/delete third")
        third_message = tg.sent_messages[-1]
        third_undo = asyncio.create_task(tg.tap(callback(tg.edits, "undodel"), from_message=third_message))
        try:
            completed, _ = await asyncio.wait({third_undo}, timeout=0.02)
            assert not completed
            assert not tg.application.job_queue.jobs()
        finally:
            refuse_send.set()
            try:
                if send_failure == "rate_limit_superseded":
                    await asyncio.wait_for(rate_limited.wait(), 2)
                    await tg.message("/delete fourth")
            finally:
                await third_undo
    finally:
        refuse_send.set()
        await second_undo

    if send_failure.startswith("rate_limit"):
        await run_scheduled_notification(tg.application, "delete-retry-notice")
    if send_failure == "rate_limit_superseded":
        assert not any(message["text"] == notice for message in tg.sent_messages)
    else:
        assert sum(message["text"] == notice for message in tg.sent_messages) == 1
        assert callback(tg.replies, "retry") == f"retry:delete:{first.data['retry_id']}"
    assert not tg.errors


@pytest.mark.asyncio
async def test_queued_undo_rate_limit_does_not_block_application_stop(telegram_chat, monkeypatch):
    tg = telegram_chat
    _, second_message, undo = await reject_delete_during_second_countdown(tg, monkeypatch)
    notice = MESSAGES["DELETE_RETRY_RESTORED"].format(slug="first")
    send_message = tg.replies.side_effect
    rate_limited = asyncio.Event()

    async def limit_notice(*args, **kwargs):
        if kwargs["text"] == notice:
            rate_limited.set()
            raise RetryAfter(60)
        return await send_message(*args, **kwargs)

    tg.replies.side_effect = limit_notice
    await tg.application.start()
    try:
        queued_undo = tg.application.create_task(tg.tap(undo, from_message=second_message))
        await asyncio.wait_for(rate_limited.wait(), 2)
        assert tg.application.job_queue.get_jobs_by_name("delete-retry-notice")
        await asyncio.wait_for(tg.application.stop(), 1)
        assert queued_undo.done()
    finally:
        if tg.application.running:
            await tg.application.stop()
    assert not any(message["text"] == notice for message in tg.sent_messages)
    assert not tg.errors


@pytest.mark.asyncio
async def test_undo_feedback_arrives_during_publish_verification(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    await tg.message("/delete first")
    countdown = tg.sent_messages[-1]
    undo = callback(tg.edits, "undodel")
    context = SimpleNamespace(user_data=tg.application.user_data[1])
    post = {"slug": "other", "title": "Original", "body": "Original", "published_at": None}
    token = token_for_slug(context, "other", fingerprint=handler_state.post_fingerprint(post))
    checking, finish, cancelled = (asyncio.Event() for _ in range(3))

    async def check_post(method, api_key, *, slug, retry, **kwargs):
        if "context" in kwargs:
            return httpx.Response(200), post
        checking.set()
        await finish.wait()
        return httpx.Response(200), {**post, "body": "Changed"}

    async def edit_message(**kwargs):
        if kwargs["text"] == MESSAGES["UNDO_DELETE_CANCELLED"].format(slug="first"):
            cancelled.set()

    monkeypatch.setattr(handler_state, "api_call", check_post)
    tg.edits.side_effect = edit_message
    await tg.application.start()
    try:
        await tg.tap(f"togglepub:publish:{token}", queued=True)
        await asyncio.wait_for(checking.wait(), 2)
        await tg.tap(undo, from_message=countdown, queued=True)
        await asyncio.wait_for(cancelled.wait(), 2)
        assert not tg.application.job_queue.jobs()
    finally:
        finish.set()
        await tg.application.stop()
    assert users_data[1].last_action == {}
    assert not tg.errors


@pytest.mark.asyncio
async def test_failed_rekey_preserves_concurrent_delete_retry(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="old", settings={"confirm_before_delete": False})
    saving, fail_save, rejected = (asyncio.Event() for _ in range(3))

    async def hold_key_save(*, updated_user):
        assert updated_user[1].api_key == "new"
        assert users_data[1].api_key == "old"
        saving.set()
        await fail_save.wait()
        raise OSError("failed key save")

    async def reject_delete(*args, **kwargs):
        rejected.set()
        return httpx.Response(403), None

    await tg.message("/delete post")
    (job,) = tg.application.job_queue.jobs()
    original_retry = job.data["retry_id"]
    job.schedule_removal()
    await tg.message("/start")
    monkeypatch.setattr(handler_basic, "save_users_data", hold_key_save)
    monkeypatch.setattr(handler_delete, "api_call", reject_delete)
    rekey = asyncio.create_task(tg.message("new"))
    await asyncio.wait_for(saving.wait(), 2)
    result = asyncio.create_task(tg.due_delete_job(job).run(tg.application))
    try:
        await asyncio.wait_for(rejected.wait(), 2)
        assert not result.done()
    finally:
        fail_save.set()
        await asyncio.gather(rekey, result)

    (error,) = tg.errors
    assert isinstance(error, OSError)
    assert users_data[1].api_key == "old"
    assert users_data[1].last_action["rejected"] is True
    assert callback(tg.edits, "retry") == f"retry:delete:{original_retry}"


@pytest.mark.asyncio
@pytest.mark.parametrize("change_key", [True, False])
async def test_failed_user_change_is_excluded_from_another_users_save(telegram_chat, monkeypatch, change_key):
    tg = telegram_chat
    previous_retry = {
        "type": "delete", "retry_id": "old-retry", "rejected": True, "slug": "post", "fingerprint": "a" * 64,
    }
    users_data[1] = UserData(api_key="old", last_action=previous_retry)
    users_data[2] = UserData(api_key="other")
    write_lock = asyncio.Lock()
    monkeypatch.setattr(storage, "_users_data_lock", write_lock)
    await storage.save_users_data()
    if change_key:
        await tg.message("/start")
    actual_replace = storage.os.replace
    saving = asyncio.Event()
    updating = None

    async def save_update(**kwargs):
        saving.set()
        await storage.save_users_data(**kwargs)

    def replace_file(source, destination):
        if asyncio.current_task() is updating:
            raise OSError("failed state save")
        return actual_replace(source, destination)

    monkeypatch.setattr(handler_basic if change_key else handler_state, "save_users_data", save_update)
    monkeypatch.setattr(storage.os, "replace", replace_file)
    async with write_lock:
        users_data[2].draft_title = "Other user's saved draft"
        other_save = asyncio.create_task(storage.save_users_data())
        await asyncio.sleep(0)
        updating = asyncio.create_task(tg.message("new") if change_key else tg.tap("retry:delete:old-retry"))
        await asyncio.wait_for(saving.wait(), 2)
    await asyncio.gather(other_save, updating)

    (error,) = tg.errors
    assert isinstance(error, OSError)
    await storage.load_users_data()
    assert users_data[1].api_key == "old"
    assert users_data[1].last_action == previous_retry
    assert users_data[2].draft_title == "Other user's saved draft"
    assert not tg.application.job_queue.jobs()
    if not change_key:
        await tg.tap("retry:delete:old-retry")
        (job,) = tg.application.job_queue.jobs()
        assert job.data["slug"] == "post"


@pytest.mark.asyncio
async def test_edit_replies_belong_to_the_current_step_after_rekey(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="old")
    post = {"slug": "post", "title": "Original", "body": "Original", "published_at": None}
    api = AsyncMock(return_value=(httpx.Response(200), post))
    monkeypatch.setattr(handler_posts, "api_call", api)

    await tg.message("/update")
    expired = tg.sent_messages[-1]
    await tg.message("/start")
    await tg.message("new")
    await tg.message("/update")
    slug_prompt = tg.sent_messages[-1]
    await tg.message("post", reply_to=expired)
    assert tg.sent_messages[-1]["text"] == MESSAGES["STALE_UPDATE_PROMPT"]
    api.assert_not_awaited()

    await tg.message("post", reply_to=slug_prompt)
    assert api.await_args.args == ("GET", "new")
    title_prompt = tg.sent_messages[-1]
    await tg.message("Old reply", reply_to=slug_prompt)
    assert tg.sent_messages[-1]["text"] == MESSAGES["STALE_UPDATE_PROMPT"]
    await tg.message("New title", reply_to=title_prompt)
    body_prompt = tg.sent_messages[-1]
    await tg.message("Old body", reply_to=title_prompt)
    assert tg.sent_messages[-1]["text"] == MESSAGES["STALE_UPDATE_PROMPT"]
    await tg.message("New body", reply_to=body_prompt)
    assert tg.sent_messages[-1]["text"] == MESSAGES["CHOOSE_PUBLICATION_OPTION"]
    assert not tg.errors


@pytest.mark.asyncio
async def test_update_preview_refuses_replacement_post(telegram_chat, monkeypatch):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key")
    post = {"slug": "post", "title": "Original", "body": "Original", "published_at": None}
    api = AsyncMock(side_effect=[
        (httpx.Response(200), post),
        (httpx.Response(200), {**post, "title": "Replacement"}),
    ])
    monkeypatch.setattr(handler_posts, "api_call", api)
    monkeypatch.setattr(handler_state, "api_call", api)
    await tg.message("/update")
    await tg.message("post")
    await tg.message("Edited title")
    await tg.message("Edited body")
    await tg.tap(callback(tg.replies, CB_UPDATE_CHOICE_PUBLISH))
    await tg.tap(callback(tg.edits, CB_SUBMIT_UPDATE))
    assert tg.edits.await_args.kwargs["text"] == MESSAGES["POST_ACTION_STALE"]
    assert [call.args[0] for call in api.await_args_list] == ["GET", "GET"]
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["send", "edit"])
async def test_lost_new_countdown_acknowledgement_does_not_leave_countdown(telegram_chat, phase):
    tg = telegram_chat
    users_data[1] = UserData(api_key="key", settings={"confirm_before_delete": False})
    original_send = tg.replies.side_effect
    expected = MESSAGES["DELETE_NOT_QUEUED"].format(slug="post")

    if phase == "send":
        async def send_and_lose_response(*args, **kwargs):
            result = await original_send(*args, **kwargs)
            if kwargs["text"] == MESSAGES["DELETE_PREPARING"].format(slug="post"):
                raise NetworkError("initial response lost")
            return result

        tg.replies.side_effect = send_and_lose_response
    else:
        async def edit_and_lose_response(**kwargs):
            if kwargs["text"].startswith("🗑️ Deleting"):
                raise NetworkError("countdown response lost")

        tg.edits.side_effect = edit_and_lose_response

    await tg.message("/delete post")
    assert not tg.application.job_queue.jobs()
    (error,) = tg.errors
    assert isinstance(error, NetworkError)
    if phase == "send":
        assert tg.sent_messages[-1]["text"] == expected
        assert not tg.edits.await_count
    else:
        displayed, corrected = tg.edits.await_args_list
        assert displayed.kwargs["message_id"] == corrected.kwargs["message_id"]
        assert corrected.kwargs["text"] == expected
        assert corrected.kwargs["reply_markup"] is None
