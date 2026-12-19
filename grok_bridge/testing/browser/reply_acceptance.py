"""Run inside the candidate image with networking disabled and an empty profile."""

import asyncio
import json
import os

from playwright.async_api import async_playwright

import app


async def run():
    os.environ.update(BRIDGE_APPEAR_TIMEOUT_SEC="3", BRIDGE_SETTLE_MAX_SEC="3.5")
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=["--no-sandbox"])
        page = await browser.new_page()
        app._page = page
        await page.route(
            "**/*", lambda route: route.fulfill(body="<html></html>", content_type="text/html")
        )
        await page.goto("https://fixture.invalid/c/fixture")
        for case in (
            "sliding",
            "wrong",
            "no_messages",
            "no_reply",
            "rerender",
            "missing",
            "multiple",
            "changing",
            "busy",
            "occupied",
            "repeat",
            "normal",
        ):
            await page.set_content("""
                <main><div data-testid="user-message">earlier</div>
                <div data-testid="assistant-message">prior</div></main>
                <div id="edit" contenteditable="true"></div>
                <button type="submit" data-testid="chat-submit">Send</button>
            """)
            await page.evaluate(
                """kind => {
                const main = document.querySelector('main');
                const editor = document.querySelector('#edit');
                if (kind === 'occupied') editor.innerText = 'draft';
                if (kind === 'repeat') main.firstElementChild.innerText = 'current';
                window.sends = 0;
                document.querySelector('button').onclick = () => {
                    window.sends++;
                    if (['sliding','repeat'].includes(kind)) main.replaceChildren();
                    function add(type, value) {
                        const el = document.createElement('div');
                        el.dataset.testid = type + '-message';
                        el.textContent = value;
                        main.appendChild(el);
                        return el;
                    }
                    if (kind === 'no_messages') { main.replaceChildren(); return; }
                    if (kind === 'rerender') main.innerHTML = main.innerHTML;
                    if (kind !== 'missing')
                        add('user', kind === 'wrong' ? 'different' : editor.innerText);
                    if (kind === 'no_reply') return;
                    const el = add('assistant','answer');
                    if (kind === 'multiple') add('assistant','extra');
                    if (kind === 'changing') setInterval(() => el.textContent += '!', 100);
                    if (kind === 'busy') el.setAttribute('aria-busy','true');
                };
            }""",
                case,
            )
            status, raw = await app._send_via_spa_ui("fixture", "current")
            assert await page.evaluate("window.sends") == (0 if case == "occupied" else 1)
            if case in ("sliding", "normal"):
                assert status == 200 and json.loads(raw)["result"]["token"] == "answer"
            else:
                assert status == 599 and "answer" not in raw and "prior" not in raw
            print("PASS", case, flush=True)
        await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
