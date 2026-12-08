import asyncio
import logging
import os
from contextlib import suppress

from dotenv import load_dotenv
from telegram import BotCommand, BotCommandScopeAllPrivateChats, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import handler_basic
import handler_delete
import handler_drafts
import handler_lists
import handler_posts
import handler_preview
import handler_settings
import handler_utils
from constants import (
    CB_CANCEL,
    CB_CHOICE_DRAFT,
    CB_CHOICE_PUBLISH,
    CB_CONFIRM_DELETE,
    CB_DELETE_PREFIX,
    CB_DRAFT_BACK,
    CB_DRAFT_CLEAR,
    CB_DRAFT_DELETE_PREFIX,
    CB_DRAFT_DONE,
    CB_DRAFT_OPEN_PREFIX,
    CB_DRAFT_PREVIEW,
    CB_DRAFT_REPLACE_PREFIX,
    CB_DRAFT_RICH_PREVIEW,
    CB_DRAFT_SAVE,
    CB_DRAFT_UNDO,
    CB_EDIT_PREFIX,
    CB_LIST_PREFIX,
    CB_POST_RICH_PREVIEW,
    CB_RETRY_PREFIX,
    CB_SETTINGS_PREFIX,
    CB_SLUGSYNC,
    CB_SUBMIT_POST,
    CB_SUBMIT_UPDATE,
    CB_TMPL_PREFIX,
    CB_TOGGLEPUB_PREFIX,
    CB_UNDO_DELETE_PREFIX,
    CB_UPDATE_CHOICE_DRAFT,
    CB_UPDATE_CHOICE_PUBLISH,
    CB_UPDATE_RICH_PREVIEW,
    CONFIRM_DELETE,
    CONFIRM_POST,
    CONFIRM_UPDATE,
    ENTER_API_KEY,
    ENTER_BODY,
    ENTER_DELETE_SLUG,
    ENTER_PUBLISH_CHOICE,
    ENTER_PUBLISH_CHOICE_UPDATE,
    ENTER_TITLE,
    ENTER_UPDATE_SLUG,
    ENTER_UPDATED_BODY,
    ENTER_UPDATED_TITLE,
    K_API_KEY_PROMPT_ID,
    K_DELETE_SLUG_PROMPT_ID,
    K_PENDING_POST_PREVIEW,
    K_POST_PREVIEW,
    K_UPDATE_PROMPT_ID,
    K_WORKFLOW,
    MESSAGES,
)
from handler_state import end_workflow
from storage import enforce_config_permissions, load_users_data

# Configure logging
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.WARNING
)


class UndoUpdateQueue(asyncio.Queue[object]):
    application: Application | None = None

    def put_nowait(self, item: object) -> None:
        app = self.application
        query = item.callback_query if isinstance(item, Update) else None
        if app is not None and app.running and query and isinstance(query.data, str):
            if query.data.startswith(CB_UNDO_DELETE_PREFIX):
                user = query.from_user
                allowed = handler_utils.allowed_user_ids()
                if user is not None and (allowed is None or user.id in allowed):
                    pending = app.user_data.get(user.id, {}).get("pending_deletes")
                    if pending and query.data in pending:
                        # Undo only cancels a pending delete. Keep conversation updates serial.
                        app.create_task(app.process_update(item), update=item)
                        return
        super().put_nowait(item)


async def _register_command_menu(application: Application) -> None:
    commands = [
        BotCommand("start", "Set up your Mataroa API key"),
        BotCommand("post", "Write a post or resume your draft"),
        BotCommand("drafts", "Browse saved drafts"),
        BotCommand("list", "Browse and manage posts"),
        BotCommand("search", "Search posts by title or body"),
        BotCommand("settings", "Adjust bot settings"),
        BotCommand("help", "Show all commands"),
    ]
    try:
        await application.bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
    except TelegramError as exc:
        logging.getLogger(__name__).warning("Could not register the command menu (%s)", type(exc).__name__)


async def _expired_workflow_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    with suppress(TelegramError):
        await update.callback_query.answer(MESSAGES["INVALID_OR_STALE_ACTION"], show_alert=True)


def _workflow_callback(handler, pattern: str, *, recover_preview: bool = False) -> CallbackQueryHandler:
    async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE):
        workflow = context.user_data.get(K_WORKFLOW)
        if not workflow or not update.callback_query.data.endswith(f":{workflow.token}"):
            await _expired_workflow_action(update, context)
            return None
        if recover_preview and (K_POST_PREVIEW in context.user_data or K_PENDING_POST_PREVIEW not in context.user_data):
            await _expired_workflow_action(update, context)
            return None
        return await handler(update, context)

    return CallbackQueryHandler(handle, pattern=pattern)


def _enter_workflow(handler):
    async def enter(update: Update, context: ContextTypes.DEFAULT_TYPE):
        previous = context.user_data.get(K_WORKFLOW)
        try:
            return await handler(update, context)
        except Exception as exc:
            if context.user_data.get(K_WORKFLOW) is previous:
                raise
            # A failed prompt must never send future text back to the previous workflow.
            end_workflow(context)
            await context.application.process_error(update=update, error=exc)
            return ConversationHandler.END

    return enter


def _workflow_text(handler, *, prompt: tuple[str, str] | None = None) -> MessageHandler:
    setup = prompt is not None and prompt[0] == K_API_KEY_PROMPT_ID

    async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE):
        message = update.message
        reply = message.reply_to_message
        if reply:
            if not setup and reply.from_user and reply.from_user.id == context.bot.id:
                if reply.text in (MESSAGES["START_WELCOME"], MESSAGES["API_KEY_SETUP_CANCELLED"]):
                    await message.reply_text(MESSAGES["STALE_API_KEY_PROMPT"])
                    return None
                # Older versions replaced cancelled setup prompts with the generic cancellation message.
                if reply.text == MESSAGES["OP_CANCELLED"]:
                    await message.reply_text(MESSAGES["INVALID_OR_STALE_ACTION"])
                    return None
            if prompt is not None and reply.message_id != context.user_data.get(prompt[0]):
                await message.reply_text(MESSAGES[prompt[1]])
                return None
        return await handler(update, context)

    return MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, handle)


def _workflow_conversation() -> ConversationHandler:
    edit_prompt = (K_UPDATE_PROMPT_ID, "STALE_UPDATE_PROMPT")
    create_choice = f"^(?:{CB_CHOICE_DRAFT}|{CB_CHOICE_PUBLISH}):"
    update_choice = f"^(?:{CB_UPDATE_CHOICE_DRAFT}|{CB_UPDATE_CHOICE_PUBLISH}):"
    return ConversationHandler(
        allow_reentry=True,
        entry_points=[
            CommandHandler("start", _enter_workflow(handler_basic.start)),
            CommandHandler("post", _enter_workflow(handler_drafts.post)),
            CommandHandler("new", _enter_workflow(handler_drafts.new_command)),
            CommandHandler("update", _enter_workflow(handler_posts.update_command)),
            CommandHandler("delete", _enter_workflow(handler_delete.delete_command)),
            CallbackQueryHandler(_enter_workflow(handler_posts.inline_edit_start), pattern=f"^{CB_EDIT_PREFIX}"),
            CallbackQueryHandler(_enter_workflow(handler_delete.inline_delete_start), pattern=f"^{CB_DELETE_PREFIX}"),
        ],
        states={
            ENTER_API_KEY: [
                _workflow_text(handler_basic.enter_api_key, prompt=(K_API_KEY_PROMPT_ID, "REPLY_TO_API_KEY_PROMPT"))
            ],
            ENTER_TITLE: [_workflow_text(handler_drafts.enter_title)],
            ENTER_BODY: [
                _workflow_text(handler_drafts.enter_body),
                CommandHandler("done", handler_drafts.draft_done),
                CommandHandler("preview", handler_drafts.draft_preview),
                CommandHandler("clear", handler_drafts.draft_clear),
                _workflow_callback(handler_drafts.draft_done, f"^{CB_DRAFT_DONE}:"),
                _workflow_callback(handler_drafts.draft_preview, f"^{CB_DRAFT_PREVIEW}:"),
                _workflow_callback(handler_preview.rich_preview, f"^{CB_DRAFT_RICH_PREVIEW}:"),
                _workflow_callback(handler_drafts.draft_clear, f"^{CB_DRAFT_CLEAR}:"),
                _workflow_callback(handler_drafts.draft_save_cb, f"^{CB_DRAFT_SAVE}:"),
                _workflow_callback(handler_drafts.draft_undo_cb, f"^{CB_DRAFT_UNDO}:"),
                _workflow_callback(handler_drafts.template_insert_cb, f"^{CB_TMPL_PREFIX}"),
            ],
            ENTER_PUBLISH_CHOICE: [_workflow_callback(handler_posts.post_publish_choice, create_choice)],
            CONFIRM_POST: [
                CallbackQueryHandler(handler_posts.confirm_post_handler, pattern=f"^{CB_SUBMIT_POST}(?::|$)"),
                CallbackQueryHandler(handler_preview.rich_preview, pattern=f"^{CB_POST_RICH_PREVIEW}(?::|$)"),
                _workflow_callback(handler_posts.post_publish_choice, create_choice, recover_preview=True),
            ],
            ENTER_UPDATE_SLUG: [_workflow_text(handler_posts.enter_update_slug, prompt=edit_prompt)],
            ENTER_UPDATED_TITLE: [_workflow_text(handler_posts.enter_updated_title, prompt=edit_prompt)],
            ENTER_UPDATED_BODY: [_workflow_text(handler_posts.enter_updated_body, prompt=edit_prompt)],
            ENTER_PUBLISH_CHOICE_UPDATE: [_workflow_callback(handler_posts.update_publish_choice, update_choice)],
            CONFIRM_UPDATE: [
                CallbackQueryHandler(handler_posts.toggle_slug_sync, pattern=f"^{CB_SLUGSYNC}(?::|$)"),
                CallbackQueryHandler(handler_preview.rich_preview, pattern=f"^{CB_UPDATE_RICH_PREVIEW}(?::|$)"),
                CallbackQueryHandler(handler_posts.confirm_post_handler, pattern=f"^{CB_SUBMIT_UPDATE}(?::|$)"),
                _workflow_callback(handler_posts.update_publish_choice, update_choice, recover_preview=True),
            ],
            ENTER_DELETE_SLUG: [
                _workflow_text(handler_delete.enter_delete_slug, prompt=(K_DELETE_SLUG_PROMPT_ID, "STALE_DELETE_PROMPT"))
            ],
            CONFIRM_DELETE: [
                CallbackQueryHandler(handler_delete.confirm_delete_handler, pattern=f"^{CB_CONFIRM_DELETE}(?::|$)")
            ],
        },
        fallbacks=[
            CommandHandler("cancel", handler_basic.cancel),
            _workflow_callback(handler_basic.cancel, f"^{CB_CANCEL}(?::|$)"),
        ],
    )


def _build_application(token: str) -> Application:
    queue = UndoUpdateQueue()
    application = (
        Application.builder()
        .token(token)
        .update_queue(queue)
        .post_init(_register_command_menu)
        .post_shutdown(handler_utils.close_http_client)
        .build()
    )
    queue.application = application

    application.add_handler(CallbackQueryHandler(handler_delete.guard_delete_countdown), group=-1)
    application.add_handler(_workflow_conversation())

    application.add_handler(CommandHandler("list", handler_lists.list_command))
    application.add_handler(CommandHandler("search", handler_lists.search_command))
    application.add_handler(CommandHandler("help", handler_basic.help_command))
    application.add_handler(CommandHandler("cancel", handler_basic.cancel))
    application.add_handler(CommandHandler("save", handler_drafts.save_draft_command))
    application.add_handler(CommandHandler("drafts", handler_drafts.drafts_command))
    application.add_handler(CommandHandler("settings", handler_settings.settings_command))
    application.add_handler(CommandHandler("status", handler_settings.status_command))

    # Callback handlers outside conversations
    application.add_handler(CallbackQueryHandler(handler_lists.list_callback, pattern=f"^{CB_LIST_PREFIX}"))
    application.add_handler(
        CallbackQueryHandler(
            handler_drafts.drafts_callback,
            pattern=f"^({CB_DRAFT_OPEN_PREFIX}|{CB_DRAFT_DELETE_PREFIX}|{CB_DRAFT_REPLACE_PREFIX}|{CB_DRAFT_BACK})",
        )
    )
    application.add_handler(CallbackQueryHandler(handler_lists.toggle_publish_handler, pattern=f"^{CB_TOGGLEPUB_PREFIX}"))
    application.add_handler(CallbackQueryHandler(handler_settings.settings_callback, pattern=f"^{CB_SETTINGS_PREFIX}"))
    application.add_handler(CallbackQueryHandler(handler_delete.undo_delete_handler, pattern=f"^{CB_UNDO_DELETE_PREFIX}"))
    application.add_handler(CallbackQueryHandler(handler_settings.retry_handler, pattern=f"^{CB_RETRY_PREFIX}"))
    approval_actions = "|".join((
        CB_CONFIRM_DELETE, CB_SUBMIT_POST, CB_SUBMIT_UPDATE, CB_POST_RICH_PREVIEW, CB_UPDATE_RICH_PREVIEW, CB_SLUGSYNC
    ))
    application.add_handler(CallbackQueryHandler(
        _expired_workflow_action, pattern=rf"^(?:(?:{approval_actions})(?::|$)|{CB_CANCEL}$|.*:w\.[0-9a-f]{{16}}$)"
    ))

    application.add_error_handler(handler_settings.error_handler)
    return application


def main() -> None:
    load_dotenv()

    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN environment variable is required.")

    enforce_config_permissions()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(load_users_data())

    _build_application(token).run_polling(bootstrap_retries=-1)


if __name__ == "__main__":
    main()
