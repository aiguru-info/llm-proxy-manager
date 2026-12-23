"""Verify the choices and the persisted value on a dedicated key."""

from playwright.sync_api import expect

from tests.conftest import BASE_URL


def _select(modal):
    return modal.locator("select:has(option[value='strict'])")


def test_default_rt_select_renders_with_all_options(key_editor):
    _, _, _, modal = key_editor
    expect(modal.get_by_text("Default refuse-tolerance (LMRH)", exact=True)).to_be_visible()
    select = _select(modal)
    expect(select).to_have_value("")
    options = select.locator("option")
    expect(options).to_have_count(4)
    assert options.evaluate_all("items => items.map(item => item.value)") == [
        "",
        "strict",
        "default",
        "lenient",
    ]
    expect(options.first).to_have_text("(none — no default)")


def test_default_rt_end_to_end_round_trip(key_editor):
    page, key_id, edit, modal = key_editor
    url = f"{BASE_URL}/api/keys/{key_id}"
    for value in ("strict", "lenient", ""):
        _select(modal).select_option(value)
        with page.expect_response(lambda r: r.url == url and r.request.method == "PATCH") as saved:
            modal.get_by_role("button", name="Save", exact=True).click()
        assert saved.value.ok
        expect(modal).to_be_hidden()
        page.reload()
        edit.click()
        expect(_select(modal)).to_have_value(value)
