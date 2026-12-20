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
        cid = "a" * 32
        await page.goto("https://grok.com/c/" + cid)
        for case in (
            "controls",
            "control_only",
            "extra_body",
            "extra_text",
            "hidden_body",
            "old_controls",
            "other_form",
            "two_editors",
            "two_sends",
            "generic_only",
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
            "switch",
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
                if (kind === 'old_controls')
                    main.firstElementChild.innerHTML = '<p>current</p><button>Edit</button>';
                window.sends = 0;
                const send = document.querySelector('[data-testid="chat-submit"]');
                window.otherClicks = 0;
                if (kind === 'other_form') {
                    const other = document.createElement('button');
                    other.type = 'submit';
                    other.onclick = () => { window.otherClicks++; location.reload(); };
                    document.body.prepend(other);
                }
                if (kind === 'two_editors') document.body.append(editor.cloneNode());
                if (kind === 'two_sends') document.body.append(send.cloneNode());
                if (kind === 'generic_only') send.removeAttribute('data-testid');
                send.onclick = () => {
                    window.sends++;
                    if (kind === 'switch') history.pushState({}, '', '/c/' + 'b'.repeat(32));
                    if (['sliding','repeat','old_controls'].includes(kind)) main.replaceChildren();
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
                    const row = main.lastElementChild;
                    if (kind === 'controls' || kind === 'old_controls')
                        row.innerHTML = '<p>current</p><button>Edit</button>';
                    if (kind === 'control_only')
                        row.innerHTML = '<button>current</button>';
                    if (kind === 'extra_body')
                        row.innerHTML = '<p>current</p><p>extra</p><button>Edit</button>';
                    if (kind === 'extra_text')
                        row.innerHTML = '<p>current</p>extra<button>Edit</button>';
                    if (kind === 'hidden_body')
                        row.innerHTML = '<p hidden>current</p><button>Edit</button>';
                    if (kind === 'no_reply') return;
                    const el = add('assistant','answer');
                    if (kind === 'multiple') add('assistant','extra');
                    if (kind === 'changing') setInterval(() => el.textContent += '!', 100);
                    if (kind === 'busy') el.setAttribute('aria-busy','true');
                };
            }""",
                case,
            )
            status, raw = await app._send_via_spa_ui(cid, "current")
            blocked = case in ("occupied", "two_editors", "two_sends", "generic_only")
            assert await page.evaluate("window.otherClicks") == 0
            assert await page.evaluate("window.sends") == (0 if blocked else 1)
            if case in ("sliding", "normal", "other_form", "controls"):
                assert status == 200 and json.loads(raw)["result"]["token"] == "answer"
            else:
                assert status == 599 and "answer" not in raw and "prior" not in raw
            print("PASS", case, flush=True)
        await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
