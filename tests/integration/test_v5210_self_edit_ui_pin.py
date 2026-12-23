"""The self-edit switch must expose a real, selectable permission."""

from playwright.sync_api import expect


def test_self_edit_ui_pin(key_editor):
    _, _, _, modal = key_editor
    expect(modal.get_by_text("Self-edit permissions", exact=True)).to_be_visible()
    toggle = modal.get_by_role("switch", name="Enable self-edit permissions")
    field = modal.get_by_role("checkbox", name="MCP tools allow-list")
    expect(toggle).not_to_be_checked()
    expect(field).to_be_hidden()
    toggle.click()
    expect(toggle).to_be_checked()
    expect(field).to_be_visible()
    field.check()
    expect(field).to_be_checked()
    toggle.click()
    expect(field).to_be_hidden()
