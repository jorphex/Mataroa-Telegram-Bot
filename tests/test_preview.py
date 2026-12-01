import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest
from telegram import Bot
from telegram.request import HTTPXRequest

from constants import (
    CB_DRAFT_RICH_PREVIEW,
    K_BODY_PARTS,
    K_TITLE,
    MAX_PREVIEW_CHARS,
    MAX_RICH_PREVIEW_CHARS,
)
from handler_preview import rich_preview
from handler_state import begin_workflow, workflow_callback_data


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400, 404])
async def test_rich_preview_sends_rendered_html_and_falls_back_if_rejected(status):
    requests = {}

    async def transport(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        requests[endpoint] = parse_qs(request.content.decode())
        if endpoint == "getMe":
            return httpx.Response(
                200, json={"ok": True, "result": {"id": 123, "is_bot": True, "first_name": "Test"}}
            )
        if endpoint == "sendRichMessage" and status != 200:
            return httpx.Response(
                status, json={"ok": False, "error_code": status, "description": "Request rejected"}
            )
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": 20, "date": 0, "chat": {"id": 10, "type": "private"}}}
        )

    markup = '<tg-button type="callback_data" data="submit_post">raw button</tg-button>'
    body = f"# Heading\n\n| Name |\n| :---: |\n| Entry |\n\n`left < right`\n\n{markup}"
    context = SimpleNamespace(user_data={K_TITLE: "Title <test>", K_BODY_PARTS: [body]})
    begin_workflow(context, "key")
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=10, type="private"),
        callback_query=SimpleNamespace(
            data=workflow_callback_data(context, CB_DRAFT_RICH_PREVIEW),
            answer=AsyncMock(),
            message=SimpleNamespace(message_thread_id=7),
        ),
    )
    request = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(transport)})
    async with Bot("123:offline", request=request) as bot:
        context.bot = bot
        await rich_preview(update, context)

    payload = requests["sendRichMessage"]
    assert payload["chat_id"] == ["10"]
    assert payload["message_thread_id"] == ["7"]
    assert "reply_markup" not in payload
    html = json.loads(payload["rich_message"][0])["html"]
    assert "Title &lt;test&gt;" in html
    assert "<h1>Heading</h1>" in html
    assert '<table>\n<tr>\n<th align="center">Name</th>' in html
    assert "<code>left &lt; right</code>" in html
    assert "&lt;tg-button" in html
    assert "<tg-button" not in html

    if status == 200:
        assert "sendMessage" not in requests
    else:
        assert requests["sendMessage"]["parse_mode"] == ["MarkdownV2"]
        assert "Heading" in requests["sendMessage"]["text"][0]


@pytest.mark.asyncio
async def test_oversize_rich_preview_uses_capped_text():
    bot = SimpleNamespace(do_api_request=AsyncMock(), send_message=AsyncMock())
    context = SimpleNamespace(bot=bot, user_data={K_BODY_PARTS: ["x" * MAX_RICH_PREVIEW_CHARS]})
    begin_workflow(context, "key")
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=10, type="private"),
        callback_query=SimpleNamespace(
            data=workflow_callback_data(context, CB_DRAFT_RICH_PREVIEW), answer=AsyncMock(), message=None
        ),
    )

    await rich_preview(update, context)

    bot.do_api_request.assert_not_awaited()
    bot.send_message.assert_awaited_once()
    text = bot.send_message.await_args.kwargs["text"]
    assert len(text) <= MAX_PREVIEW_CHARS
    assert "…" in text
