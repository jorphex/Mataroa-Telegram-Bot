import asyncio
import logging
import secrets
from collections.abc import Callable, Coroutine
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from typing import Any, Optional
from weakref import ref

import httpx
from apscheduler.jobstores.base import JobLookupError
from telegram import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import KeyboardButtonStyle
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    ApplicationHandlerStop,
    ContextTypes,
    ConversationHandler,
    Job,
)

from constants import (
    CB_CANCEL,
    CB_CONFIRM_DELETE,
    CB_DELETE_PREFIX,
    CB_UNDO_DELETE_PREFIX,
    CONFIRM_DELETE,
    DELETE_GRACE_SEC,
    DELETE_START_TOLERANCE_SEC,
    ENTER_DELETE_SLUG,
    K_DELETE_CONFIRMATION,
    K_DELETE_SLUG_PROMPT_ID,
    K_WORKFLOW,
    MESSAGES,
)
from handler_state import (
    RetryAction,
    begin_workflow,
    end_workflow,
    gate_callback,
    invalidate_posts_cache,
    persist_retry_action,
    post_fingerprint,
    record_retry_action,
    resolve_post_action,
    restore_retry_action,
    retry_callback_data,
    retry_state_lock,
    workflow_callback_data,
)
from handler_ui import cancel_keyboard, retry_keyboard
from handler_utils import (
    api_call,
    definite_write_rejection,
    ensure_allowed,
    ensure_api_key_or_prompt,
    ensure_private,
    http_2xx,
    is_valid_slug,
    save_users_data,
    send_or_edit,
    telegram_edit_unchanged,
    telegram_request_not_sent,
    with_status,
)
from storage import users_data

logger = logging.getLogger(__name__)
_DUE_JOB_TIME = datetime(1970, 1, 1, tzinfo=timezone.utc)
_NOTIFICATION_NOT_BEFORE = "delete_notification_not_before"


@dataclass(frozen=True)
class DeleteTarget:
    api_key: str = field(repr=False)
    slug: str
    fingerprint: str


@dataclass(frozen=True)
class DeleteConfirmation:
    target: DeleteTarget
    callback_data: str


@dataclass
class PendingDelete:
    user_id: int
    target: DeleteTarget
    undo_callback: str = field(default_factory=lambda: f"{CB_UNDO_DELETE_PREFIX}{secrets.token_hex(8)}")
    job: Job | None = None
    wakeup: asyncio.TimerHandle | None = None
    started: bool = False
    undone: bool = False
    transition: asyncio.Lock = field(default_factory=asyncio.Lock)
    message_key: tuple[int, int] | None = None
    result_retry: str | None = None
    result_pending: bool = False
    after_result: list[Callable[[], Coroutine[Any, Any, None]]] = field(default_factory=list)
    retry_attempt: RetryAction | None = None
    previous_action: dict | None = None
    retry_source: dict | None = None
    replacing: "PendingDelete | None" = None
    cancelled_by_original: bool = False


def _pending_deletes(context: ContextTypes.DEFAULT_TYPE) -> dict[str, PendingDelete]:
    return context.user_data.setdefault("pending_deletes", {})


def _protect_countdown(context: ContextTypes.DEFAULT_TYPE, deletion: PendingDelete, message: Message) -> None:
    deletion.message_key = (message.chat_id, message.message_id)
    context.user_data.setdefault("delete_countdowns", {})[deletion.message_key] = deletion


def _release_countdown(context: ContextTypes.DEFAULT_TYPE, deletion: PendingDelete) -> None:
    if deletion.result_pending:
        return
    countdowns = context.user_data.get("delete_countdowns", {})
    if countdowns.get(deletion.message_key) is deletion:
        del countdowns[deletion.message_key]


async def guard_delete_countdown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    message = query.message
    if message is None or (isinstance(query.data, str) and query.data.startswith(CB_UNDO_DELETE_PREFIX)):
        return
    owner = context.user_data.get("delete_countdowns", {}).get((message.chat_id, message.message_id))
    if owner is not None and (owner.result_retry is None or query.data != owner.result_retry):
        with suppress(TelegramError):
            await query.answer(MESSAGES["DELETE_COUNTDOWN_ACTIVE"], show_alert=True)
        raise ApplicationHandlerStop


async def _read_delete_target(api_key: str, slug: str) -> tuple[DeleteTarget | None, httpx.Response | None]:
    try:
        response, post = await api_call("GET", api_key, slug=slug, retry=False)
    except Exception:
        logger.exception("Failed to read delete target")
        return None, None
    fingerprint = post_fingerprint(post, slug=slug) if http_2xx(response) else None
    if fingerprint is None:
        return None, response
    return DeleteTarget(api_key, slug, fingerprint), response


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return None
    if not await ensure_private(update, context):
        return None
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return None
    begin_workflow(context, users_data[user_id].api_key)
    if context.args:
        slug_arg = context.args[0]
        if not is_valid_slug(slug_arg):
            return await _prompt_for_delete_slug(update, context, MESSAGES["PROMPT_VALID_SLUG"])
        return await _begin_delete(update, context, slug_arg)
    return await _prompt_for_delete_slug(update, context, "✏️ Enter the slug of the post you want to delete:")


async def _prompt_for_delete_slug(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    prompt = await update.message.reply_text(text, reply_markup=cancel_keyboard(context))
    context.user_data[K_DELETE_SLUG_PROMPT_ID] = prompt.message_id
    return ENTER_DELETE_SLUG


async def inline_delete_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return None
    if not await ensure_private(update, context):
        return None
    if not await gate_callback(query, context):
        return None
    # Ensure API key configured
    user_id = await ensure_api_key_or_prompt(update, context)
    if not user_id:
        return None
    tok = query.data.split(CB_DELETE_PREFIX, 1)[1]
    reference = resolve_post_action(context, tok)
    if reference is None:
        await query.edit_message_text(MESSAGES["POST_ACTION_STALE"])
        return None
    slug, fingerprint = reference
    return await _begin_delete(update, context, slug, expected_fingerprint=fingerprint)


async def enter_delete_slug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_allowed(update, context):
        return ENTER_DELETE_SLUG
    workflow = context.user_data.get(K_WORKFLOW)
    message = update.message
    user = users_data.get(message.from_user.id)
    if not workflow or not user or workflow.api_key != user.api_key:
        end_workflow(context)
        await message.reply_text(MESSAGES["INVALID_OR_STALE_ACTION"])
        return ConversationHandler.END
    slug = message.text.strip()
    if not slug or not is_valid_slug(slug):
        return await _prompt_for_delete_slug(update, context, MESSAGES["PROMPT_VALID_SLUG"])
    return await _begin_delete(update, context, slug)


async def _begin_delete(
    update: Update, context: ContextTypes.DEFAULT_TYPE, slug: str, *, expected_fingerprint: str | None = None
):
    user = users_data[update.effective_user.id]
    target, response = await _read_delete_target(user.api_key, slug)
    if expected_fingerprint is not None:
        if target is None or target.fingerprint != expected_fingerprint:
            invalidate_posts_cache(context)
            await send_or_edit(update, MESSAGES["POST_ACTION_STALE"])
            return None
        begin_workflow(context, user.api_key)
    if target is None:
        end_workflow(context)
        invalidate_posts_cache(context)
        await send_or_edit(update, with_status(MESSAGES["DELETE_TARGET_UNVERIFIED"].format(slug=slug), response))
        return ConversationHandler.END
    if not user.settings.get("confirm_before_delete", True):
        return await _finish_delete(update, context, target)

    confirmation = DeleteConfirmation(target, f"{CB_CONFIRM_DELETE}:{secrets.token_hex(8)}")
    keyboard = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(
                MESSAGES["BUTTON_YES_DELETE"],
                callback_data=confirmation.callback_data,
                style=KeyboardButtonStyle.DANGER,
            ),
            InlineKeyboardButton(
                MESSAGES["BUTTON_CANCEL"], callback_data=workflow_callback_data(context, CB_CANCEL)
            ),
        ]]
    )
    await send_or_edit(update, MESSAGES["CONFIRM_DELETE"].format(slug=slug), reply_markup=keyboard)
    context.user_data[K_DELETE_CONFIRMATION] = confirmation
    return CONFIRM_DELETE


async def _finish_delete(update: Update, context: ContextTypes.DEFAULT_TYPE, target: DeleteTarget):
    end_workflow(context)
    try:
        await schedule_delete_with_undo(update, context, target)
    except Exception as exc:
        await context.application.process_error(update=update, error=exc)
    return ConversationHandler.END


async def schedule_delete_with_undo(
    update: Update, context: ContextTypes.DEFAULT_TYPE, target: DeleteTarget, *, retry_action: dict | None = None
) -> None:
    user_id = update.effective_user.id
    user = users_data[user_id]
    slug = target.slug

    pending = _pending_deletes(context)
    existing = next((
        item for item in pending.values()
        if not item.undone and item.target.api_key == target.api_key and item.target.slug == slug
    ), None)
    if existing and existing.started:
        await send_or_edit(update, MESSAGES["DELETE_ALREADY_STARTED"].format(slug=slug))
        return

    deletion = PendingDelete(user_id, target, retry_source=retry_action, replacing=existing)
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton(
            MESSAGES["BUTTON_UNDO_DELETE"], callback_data=deletion.undo_callback
        )]]
    )
    text = MESSAGES["DELETING_IN"].format(slug=slug, seconds=DELETE_GRACE_SEC)
    pending[deletion.undo_callback] = deletion
    query = update.callback_query
    message = query.message if query else None
    retry_attempt = None
    delivery_rejected = False
    retired = None
    try:
        if retry_action is not None:
            # Consume the old Retry before Telegram can deliver an Undo.
            async with retry_state_lock(context):
                retry_attempt = await record_retry_action(user_id, "delete", slug=slug, fingerprint=target.fingerprint)
        if deletion.undone:
            return
        try:
            if query:
                if message is not None:
                    _protect_countdown(context, deletion, message)
                await query.edit_message_text(text, reply_markup=keyboard)
            else:
                message = await update.message.reply_text(MESSAGES["DELETE_PREPARING"].format(slug=slug))
                _protect_countdown(context, deletion, message)
                if deletion.undone:
                    return
                await message.edit_text(text, reply_markup=keyboard)
        except TelegramError as error:
            delivery_rejected = isinstance(error, (BadRequest, Forbidden, RetryAfter)) or telegram_request_not_sent(error)
            raise
        # The original job can run until delivery. Coordinate its start with the durable handoff.
        handoff = existing.transition if existing else nullcontext()
        async with handoff:
            if deletion.undo_callback not in pending:
                return
            if not (existing and existing.started):
                retired = await _arm_delete(
                    context, deletion, user_id, message, retry_attempt=retry_attempt
                )
                if retired is None:
                    return
        if retired is not None:
            try:
                if retired.message_key is not None and retired.message_key != deletion.message_key:
                    await notify_delete_result(
                        context, *retired.message_key, MESSAGES["DELETE_COUNTDOWN_REPLACED"], owner=retired
                    )
            finally:
                _release_countdown(context, retired)
            return
        if pending.pop(deletion.undo_callback, None) and message is not None:
            await notify_delete_result(
                context, message.chat_id, message.message_id, MESSAGES["DELETE_ALREADY_STARTED"].format(slug=slug),
                owner=deletion,
            )
    except Exception:
        preserve_retry_message = retry_action is not None and (retry_attempt is None or delivery_rejected)
        if not preserve_retry_message and pending.pop(deletion.undo_callback, None):
            await notify_delete_result(
                context,
                message.chat_id if message else update.effective_chat.id,
                message.message_id if message else None,
                MESSAGES["DELETE_NOT_QUEUED"].format(slug=slug),
                owner=deletion,
            )
        raise
    finally:
        if deletion.job is None:
            pending.pop(deletion.undo_callback, None)
            if delivery_rejected and retry_action is not None and retry_attempt is not None and not deletion.undone:
                async with retry_state_lock(context):
                    if user.last_action is retry_attempt:
                        await restore_retry_action(user_id, retry_action)
            if deletion.cancelled_by_original:
                # The outgoing countdown edit may still have been in flight when Undo arrived.
                correction = partial(_send_undo_result, context, deletion)
                if existing is not None and existing.result_pending:
                    existing.after_result.append(correction)
                else:
                    await correction()
            elif not deletion.undone:
                _release_countdown(context, deletion)


async def _arm_delete(
    context: ContextTypes.DEFAULT_TYPE,
    deletion: PendingDelete,
    user_id: int,
    message: Message | None,
    *,
    retry_attempt: RetryAction | None,
) -> PendingDelete | None:
    async with retry_state_lock(context):
        user = users_data[user_id]
        previous_action = user.last_action
        pending = _pending_deletes(context)
        target = deletion.target
        action = retry_attempt
        if action is None:
            action = await record_retry_action(user_id, "delete", slug=target.slug, fingerprint=target.fingerprint)
            deletion.previous_action = previous_action
        deletion.retry_attempt = action
        try:
            if deletion.undo_callback not in pending:
                return None
            loop = asyncio.get_running_loop()
            ready_at = loop.time() + DELETE_GRACE_SEC
            deletion.job, deletion.wakeup = _queue_at_elapsed_deadline(
                context,
                execute_delete_job,
                ready_at,
                user_id=user_id,
                data={
                    "slug": target.slug,
                    "undo_callback": deletion.undo_callback,
                    "chat_id": message.chat_id if message is not None else None,
                    "message_id": message.message_id if message is not None else None,
                    "retry_id": action["retry_id"],
                    "ready_at": ready_at,
                },
            )
            replacing = deletion.replacing
            deletion.replacing = None
            if replacing is not None and not replacing.undone and pending.pop(replacing.undo_callback, None):
                _cancel_delete_job(replacing)
                _rebase_delete_retries(context, replacing)
                return replacing
            return None
        finally:
            if retry_attempt is None and deletion.job is None and user.last_action is action:
                await restore_retry_action(user_id, previous_action)


def _cancel_delete_job(deletion: PendingDelete) -> None:
    if deletion.wakeup is not None:
        deletion.wakeup.cancel()
        deletion.wakeup = None
    with suppress(Exception):
        deletion.job.schedule_removal()


def _rebase_delete_retries(context: ContextTypes.DEFAULT_TYPE, deletion: PendingDelete) -> None:
    # A newer countdown must skip attempts that were cancelled or replaced.
    for other in _pending_deletes(context).values():
        if other.previous_action is deletion.retry_attempt:
            other.previous_action = deletion.previous_action


async def _restore_delete_retry(
    context: ContextTypes.DEFAULT_TYPE, deletion: PendingDelete, *, expired: bool = False
) -> RetryAction | None:
    async with retry_state_lock(context):
        if expired and deletion.retry_source is not None:
            retry = RetryAction(**(deletion.retry_source | {"retry_id": secrets.token_hex(8)}))
            retry.needs_notice = True
            deletion.previous_action = retry
        _rebase_delete_retries(context, deletion)
        user = users_data.get(deletion.user_id)
        if user is None or user.api_key != deletion.target.api_key or user.last_action is not deletion.retry_attempt:
            return None
        previous = deletion.previous_action or {}
        notice = previous if isinstance(previous, RetryAction) and previous.needs_notice else None
        mark_rejected = notice is not None and previous.get("rejected") is not True
        if mark_rejected:
            previous["rejected"] = True
        if await restore_retry_action(deletion.user_id, previous):
            return notice
        if mark_rejected:
            previous.pop("rejected", None)
        return None


async def _delete_result_markup(
    context: ContextTypes.DEFAULT_TYPE, owner: PendingDelete, reply_markup: InlineKeyboardMarkup | None
) -> tuple[bool, InlineKeyboardMarkup | None]:
    if owner.message_key is None:
        return True, reply_markup
    # A visible Retry can be saving its new attempt before taking over the message.
    retry_save = retry_state_lock(context) if owner.result_retry is not None else nullcontext()
    async with retry_save:
        countdowns = context.user_data.get("delete_countdowns", {})
        if countdowns.get(owner.message_key) is not owner:
            return False, None
        if reply_markup is not None and owner.result_retry is not None and owner.retry_attempt is not None:
            user = users_data.get(owner.user_id)
            if user is None or user.last_action is not owner.retry_attempt:
                owner.retry_attempt.needs_notice = True
                return True, None
    return True, reply_markup


async def notify_delete_result(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: Optional[int],
    message_id: Optional[int],
    text: str,
    *,
    owner: PendingDelete,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    after_rate_limit: bool = False,
    fallback_on_uncertain_edit: bool = True,
    query: CallbackQuery | None = None,
) -> bool:
    """Deliver the result or return True if delivery was deferred."""
    if chat_id is None:
        return False

    def defer(ready_at: float, edit_message_id: int | None, after_rate_limit: bool) -> bool:
        async def resume(context: ContextTypes.DEFAULT_TYPE) -> None:
            deferred = False
            try:
                current, markup = await _delete_result_markup(context, owner, reply_markup)
                if current:
                    deferred = await notify_delete_result(
                        context, chat_id, edit_message_id, text, owner=owner, reply_markup=markup,
                        after_rate_limit=after_rate_limit, fallback_on_uncertain_edit=fallback_on_uncertain_edit,
                    )
            finally:
                if not deferred:
                    await _finish_delete_result(context, owner)

        _queue_at_elapsed_deadline(context, resume, ready_at, name="delete-result", user_id=owner.user_id)
        owner.result_pending = True
        return True

    bot = context.application.bot
    retried_unsent_edit = False
    while True:
        if (ready_at := _notification_cooldown(context)) is not None:
            return defer(ready_at, message_id, after_rate_limit)
        try:
            if message_id is None:
                await bot.send_message(chat_id, text=text, reply_markup=reply_markup)
            elif query is not None:
                await query.edit_message_text(text=text, reply_markup=reply_markup)
            else:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup,
                )
        except RetryAfter as error:
            ready_at = _record_notification_cooldown(context, error)
            if not after_rate_limit:
                return defer(ready_at, message_id, True)
            if message_id is not None:
                # A second edit cooldown delays the first fallback send.
                return defer(ready_at, None, False)
        except Exception as error:
            if message_id is None or telegram_edit_unchanged(error):
                return False
            current, reply_markup = await _delete_result_markup(context, owner, reply_markup)
            if not current:
                return False
            unsent = isinstance(error, TelegramError) and telegram_request_not_sent(error)
            if unsent and not retried_unsent_edit:
                retried_unsent_edit = True
                continue
            if fallback_on_uncertain_edit or unsent or isinstance(error, (BadRequest, Forbidden)):
                message_id = None
                after_rate_limit = False
                continue
            # The edit may already have confirmed Undo in the chat.
        return False


def _notification_cooldown(context: ContextTypes.DEFAULT_TYPE) -> float | None:
    ready_at = context.user_data.get(_NOTIFICATION_NOT_BEFORE, 0.0)
    return ready_at if asyncio.get_running_loop().time() < ready_at else None


def _record_notification_cooldown(context: ContextTypes.DEFAULT_TYPE, error: RetryAfter) -> float:
    # Both notification paths use the same private chat, including in job callbacks.
    delay = error.retry_after
    seconds = delay if isinstance(delay, int) else delay.total_seconds()
    ready_at = max(
        context.user_data.get(_NOTIFICATION_NOT_BEFORE, 0.0), asyncio.get_running_loop().time() + seconds,
    )
    context.user_data[_NOTIFICATION_NOT_BEFORE] = ready_at
    return ready_at


def _queue_at_elapsed_deadline(
    context: ContextTypes.DEFAULT_TYPE,
    callback: Callable[[ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]],
    ready_at: float,
    *,
    user_id: int,
    name: str | None = None,
    data: dict | None = None,
) -> tuple[Job, asyncio.TimerHandle]:
    # APScheduler uses wall time. Park the job until the event loop's elapsed timer
    # makes it due. PTB still owns the job and can discard it on shutdown.
    job = context.job_queue.run_once(
        callback, _DUE_JOB_TIME, name=name, user_id=user_id, data=data,
        job_kwargs={"next_run_time": None, "misfire_grace_time": None},
    )
    pending_job = ref(job.job)
    loop = asyncio.get_running_loop()

    def wake() -> None:
        scheduled = pending_job()
        if scheduled is None:
            return
        if loop.time() < ready_at:
            loop.call_at(ready_at, wake)
            return
        with suppress(JobLookupError):
            scheduled.modify(next_run_time=_DUE_JOB_TIME)

    return job, loop.call_at(ready_at, wake)


async def _finish_delete_result(context: ContextTypes.DEFAULT_TYPE, owner: PendingDelete) -> None:
    owner.result_pending = False
    _release_countdown(context, owner)
    waiting, owner.after_result = owner.after_result, []
    for follow_up in waiting:
        await follow_up()


async def execute_delete_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Execute the actual delete call after the grace period and edit the pending message."""
    job = context.job
    data = job.data
    undo_callback = data["undo_callback"]
    pending = _pending_deletes(context)
    deletion = pending.get(undo_callback)
    if deletion is None:
        return
    loop = asyncio.get_running_loop()
    target = deletion.target
    slug = target.slug
    async with deletion.transition:
        if undo_callback not in pending or deletion.job is not job or deletion.started or deletion.undone:
            return
        # A replacement can hold the transition through its durable retry-state save.
        lateness = loop.time() - data["ready_at"]
        if lateness < 0:
            return
        expired = lateness > DELETE_START_TOLERANCE_SEC
        if expired:
            deletion.undone = True
        else:
            current, checked = await _read_delete_target(target.api_key, slug)
            if undo_callback not in pending or deletion.undone:
                return
            if current == target:
                deletion.started = True
            else:
                del pending[undo_callback]

    try:
        if expired:
            restored = await _restore_delete_retry(context, deletion, expired=True)
            del pending[undo_callback]
            chat_id = data["chat_id"]
            await notify_delete_result(
                context, chat_id, data["message_id"], MESSAGES["DELETE_COUNTDOWN_EXPIRED"].format(slug=slug),
                owner=deletion,
            )
            if restored is not None and chat_id is not None:
                await _send_retry_after_result(context, deletion, chat_id, restored)
        elif current == target:
            await _delete_verified_post(context, deletion, job)
        else:
            invalidate_posts_cache(context)
            changed = current is not None or (checked is not None and checked.status_code in (404, 410))
            message_key = "DELETE_TARGET_CHANGED" if changed else "DELETE_TARGET_UNVERIFIED"
            await notify_delete_result(
                context, data["chat_id"], data["message_id"], MESSAGES[message_key].format(slug=slug), owner=deletion
            )
    finally:
        pending.pop(undo_callback, None)
        _release_countdown(context, deletion)


async def _delete_verified_post(context: ContextTypes.DEFAULT_TYPE, deletion: PendingDelete, job: Job) -> None:
    target = deletion.target
    slug = target.slug
    data = job.data
    user_id = job.user_id
    chat_id = data["chat_id"]
    message_id = data["message_id"]

    try:
        response, _ = await api_call("DELETE", target.api_key, slug=slug, retry=False)
    except Exception:
        logger.exception("Delete job failed")
        response = None
    success = http_2xx(response)
    rejected = definite_write_rejection(response)
    missing = response is not None and response.status_code in (404, 410)
    if success or not rejected or missing:
        invalidate_posts_cache(context)

    retry_markup = None
    if success or (rejected and not missing):
        async with retry_state_lock(context):
            user = users_data.get(user_id)
            action = user.last_action if user is not None else {}
            if action.get("retry_id") == data["retry_id"]:
                if success:
                    user.last_action = {}
                    try:
                        await save_users_data()
                    except Exception:
                        logger.exception("Failed to save delete retry state")
                else:
                    rejected_action = RetryAction(**(action | {"rejected": True}))
                    if await persist_retry_action(user_id, rejected_action):
                        deletion.retry_attempt = rejected_action
                        retry_markup = retry_keyboard(rejected_action)
                        deletion.result_retry = retry_callback_data("delete", rejected_action["retry_id"])
            elif not success and user is not None and user.api_key == target.api_key and deletion.retry_attempt is not None:
                # Undo of a newer countdown can make this rejection current again.
                deletion.retry_attempt.needs_notice = True

    del _pending_deletes(context)[deletion.undo_callback]
    if success:
        text = MESSAGES["POST_DELETED"].format(slug=slug)
    else:
        message_key = "FAILED_DELETE_POST_FMT" if rejected else "DELETE_OUTCOME_UNKNOWN"
        text = with_status(MESSAGES[message_key].format(slug=slug), response)
    await notify_delete_result(context, chat_id, message_id, text, reply_markup=retry_markup, owner=deletion)


async def _show_delete_cancelled(
    context: ContextTypes.DEFAULT_TYPE, query: CallbackQuery, deletion: PendingDelete, *,
    original: PendingDelete | None = None,
) -> PendingDelete:
    with suppress(Exception):
        await query.answer()
    last = deletion
    if original is not None and original.message_key is not None and original.message_key != deletion.message_key:
        # Finish each correction before sending the next notification in this chat.
        original.result_pending = True
        deletion.after_result.append(partial(_send_undo_result, context, original))
        last = original
    await _send_undo_result(context, deletion, query=query)
    return last


async def _send_undo_result(
    context: ContextTypes.DEFAULT_TYPE, deletion: PendingDelete, *, query: CallbackQuery | None = None,
) -> None:
    deferred = False
    try:
        text = MESSAGES["UNDO_DELETE_CANCELLED"].format(slug=deletion.target.slug)
        if deletion.message_key is not None:
            if query is None:
                current, _ = await _delete_result_markup(context, deletion, None)
                if not current:
                    return
            deferred = await notify_delete_result(
                context, *deletion.message_key, text, owner=deletion, fallback_on_uncertain_edit=False, query=query,
            )
        elif query is not None:
            with suppress(Exception):
                await query.edit_message_text(text)
    finally:
        if not deferred:
            await _finish_delete_result(context, deletion)


async def _send_retry_after_result(
    context: ContextTypes.DEFAULT_TYPE, owner: PendingDelete, chat_id: int, action: RetryAction,
) -> None:
    send = partial(_send_restored_delete_retry, context, owner.user_id, chat_id, action)
    if owner.result_pending:
        owner.after_result.append(send)
    else:
        await send()


async def _send_restored_delete_retry(
    context: ContextTypes.DEFAULT_TYPE, user_id: int, chat_id: int, action: RetryAction, *,
    attempts: int = 2, scheduled: bool = False,
) -> None:
    async with action.notice_lock:
        if scheduled:
            action.notice_scheduled = False
        elif action.notice_scheduled:
            return
        for attempt in range(attempts):
            async with retry_state_lock(context):
                user = users_data.get(user_id)
                if not action.needs_notice or user is None or user.last_action is not action:
                    return
            if (ready_at := _notification_cooldown(context)) is not None:
                _defer_restored_delete_retry(context, user_id, chat_id, action, ready_at, attempts - attempt)
                return
            try:
                await context.application.bot.send_message(
                    chat_id, text=MESSAGES["DELETE_RETRY_RESTORED"].format(slug=action["slug"]),
                    reply_markup=retry_keyboard(action),
                )
            except RetryAfter as error:
                ready_at = _record_notification_cooldown(context, error)
                if attempt + 1 < attempts:
                    _defer_restored_delete_retry(context, user_id, chat_id, action, ready_at, attempts - attempt - 1)
                return
            except (BadRequest, Forbidden):
                return
            except TelegramError as error:
                if telegram_request_not_sent(error):
                    continue
                # Telegram may have delivered the message before the response was lost.
            action.needs_notice = False
            return


def _defer_restored_delete_retry(
    context: ContextTypes.DEFAULT_TYPE, user_id: int, chat_id: int, action: RetryAction, ready_at: float, attempts: int
) -> None:
    async def deliver(context: ContextTypes.DEFAULT_TYPE) -> None:
        await _send_restored_delete_retry(context, user_id, chat_id, action, attempts=attempts, scheduled=True)

    _queue_at_elapsed_deadline(context, deliver, ready_at, name="delete-retry-notice", user_id=user_id)
    action.notice_scheduled = True


async def undo_delete_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle Undo action for a scheduled deletion if still pending."""
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    pending = _pending_deletes(context)
    deletion = pending.get(query.data)
    original = deletion.replacing if deletion is not None else None
    if deletion is None or deletion.started or deletion.undone or (original is not None and original.started):
        with suppress(Exception):
            await query.answer(MESSAGES["TOO_LATE_UNDO"], show_alert=True)
        return
    deletion.undone = True
    replacement = None
    if deletion.job is None:
        del pending[query.data]
        if original is None or original.undone or original.undo_callback not in pending:
            await _show_delete_cancelled(context, query, deletion)
            return
        # The replacement button is already visible. Stop the original before either job can advance.
        original.undone = True
    else:
        replacement = next((item for item in pending.values() if item.replacing is deletion), None)
        if replacement is not None:
            replacement.undone = True
            replacement.cancelled_by_original = True
            replacement.result_pending = True
            del pending[replacement.undo_callback]
    armed = original if original is not None else deletion
    _cancel_delete_job(armed)
    deletion.result_pending = True
    restored, last_result = await asyncio.gather(
        _restore_delete_retry(context, armed), _show_delete_cancelled(context, query, deletion, original=original)
    )
    del pending[armed.undo_callback]
    if restored is not None:
        await _send_retry_after_result(context, replacement or last_result, update.effective_chat.id, restored)


async def confirm_delete_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await ensure_allowed(update, context):
        return ConversationHandler.END
    if not await ensure_private(update, context):
        return ConversationHandler.END
    confirmation = context.user_data.get(K_DELETE_CONFIRMATION)
    user = users_data.get(update.effective_user.id)
    active = confirmation and user and confirmation.target.api_key == user.api_key
    if not active or query.data != confirmation.callback_data:
        with suppress(Exception):
            await query.answer(MESSAGES["INVALID_OR_STALE_ACTION"], show_alert=True)
        return CONFIRM_DELETE if active else ConversationHandler.END
    if not await gate_callback(query, context):
        return CONFIRM_DELETE
    return await _finish_delete(update, context, confirmation.target)
