"""Exercise one create operation per isolated browser page with external networking off."""

import asyncio
import io
import json
import logging
from unittest.mock import AsyncMock

from playwright.async_api import async_playwright

import app

CHAT_ID = "12345678-1111-2222-3333-123456789012"
HOME = "https://grok.com/"


async def check(browser, case):
    page = await browser.new_page()
    app._page = page
    app._cookies_dict = AsyncMock(return_value={"sso": "fixture", "x-userid": "fixture"})
    html = """
        <textarea></textarea>
        <button data-testid="chat-submit">Send</button>
        <script>
        window.sends = 0;
        const editor = document.querySelector('textarea');
        if (CASE === 'draft') editor.value = 'private draft';
        if (CASE === 'changed') editor.oninput = () => editor.value = 'different';
        if (CASE === 'redirect') history.replaceState({}, '', '/c/' + CHAT);
        document.querySelector('button').onclick = () => {
            window.sends++;
            if (CASE !== 'timeout') history.pushState({}, '', '/c/' + CHAT + '?q=private');
        };
        </script>
    """.replace("CASE", json.dumps(case)).replace("CHAT", json.dumps(CHAT_ID))
    await page.route("**/*", lambda route: route.fulfill(body=html, content_type="text/html"))
    if case == "previous":
        await page.goto(HOME + "c/" + CHAT_ID)
    result = await app.create_new_conversation()
    if case == "success":
        assert result == {"conversation_id": CHAT_ID, "method": "ui_send"}
    else:
        assert result.status_code in (409, 502)
        assert json.loads(result.body)["conversation_id"] is None
        assert b"private" not in result.body
    sends = await page.evaluate("window.sends")
    assert sends == (1 if case in ("success", "previous", "timeout") else 0)
    if case == "draft":
        assert await page.locator("textarea").input_value() == "private draft"
    await page.close()
    print("PASS", case, sends, flush=True)


async def run():
    records = io.StringIO()
    app.logger.handlers = [logging.StreamHandler(records)]
    app.logger.propagate = False
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=["--no-sandbox"])
        for case in ("success", "previous", "draft", "redirect", "changed", "timeout"):
            await check(browser, case)
        await browser.close()
    assert "private" not in records.getvalue() and CHAT_ID not in records.getvalue()


if __name__ == "__main__":
    asyncio.run(run())
