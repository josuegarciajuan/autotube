"""Tests for end-screen flow verification in pipeline.youtube_browser.

Uses a fake Playwright page (no real browser/YouTube Studio) to ensure that
failed mandatory steps abort before saving and that success is only reported
with real confirmation.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pipeline.youtube_browser as yb  # noqa: E402


class _FakeKeyboard:
    def __init__(self):
        self.pressed = []

    def press(self, key):
        self.pressed.append(key)


class _FakeDialog:
    def __init__(self, visible=True):
        self.visible = visible

    def is_visible(self):
        return self.visible

    def query_selector(self, selector):
        return None


class _FakePage:
    """Minimal fake page implementing the calls used by _do_add_endscreen."""

    def __init__(self, **state):
        self.url = ""
        self.closed = False
        self.keyboard = _FakeKeyboard()
        self.add_button_found = state.get("add_button_found", True)
        self.menu_missing = set(state.get("menu_missing", ()))
        self.dialog_present = state.get("dialog_present", True)
        self.picker_option_count = state.get("picker_option_count", 3)
        self.picker_select_ok = state.get("picker_select_ok", True)
        self.existing_count = state.get("existing_count", 0)
        self.dynamic_elements = state.get("dynamic_elements", True)
        self.save_visible = state.get("save_visible", True)
        self.configured_confirm = state.get("configured_confirm", "button")
        self.save_confirm_state = ""
        self.save_clicks = 0
        self.menu_clicks = []
        self.add_clicks = 0
        self.picker_select_clicks = 0

    def goto(self, url, **kwargs):
        self.url = url

    def title(self):
        return "Fake Studio"

    def close(self):
        self.closed = True

    def query_selector(self, selector):
        if selector == yb.SEL_EDIT_BTN or "Editar" in selector:
            return None  # assume already in editor
        if '[role="dialog"]' in selector:
            if self.dialog_present:
                return _FakeDialog(visible=True)
            return None
        return None

    def _current_elements(self):
        n = self.existing_count
        if self.dynamic_elements:
            if "Suscribirse" in self.menu_clicks:
                n += 1
            if "Vídeo" in self.menu_clicks and self.picker_select_clicks > 0:
                n += 1
        return n

    def evaluate(self, script, arg=None):
        if "/* es:editor-ready */" in script:
            return bool(self.add_button_found)
        if "/* es:check-existing */" in script:
            return self._current_elements()
        if "/* es:click-add */" in script:
            if self.add_button_found:
                self.add_clicks += 1
                return True
            return False
        if "/* es:click-menu-item */" in script:
            text = arg
            if text in self.menu_missing:
                return False
            self.menu_clicks.append(text)
            return True
        if "/* es:picker-options */" in script:
            if not self.dialog_present:
                return -1
            return self.picker_option_count
        if "/* es:picker-select */" in script:
            if not self.picker_select_ok:
                return False
            self.picker_select_clicks += 1
            return True
        if "/* es:save-enabled */" in script:
            return bool(self.save_visible)
        if "/* es:save-confirm */" in script:
            return self.save_confirm_state
        if "ytcp-promo-page" in script and "remove" in script:
            return None
        if "document.querySelector('#save-button')?.click()" in script:
            self.save_clicks += 1
            self.save_confirm_state = self.configured_confirm
            return None
        raise AssertionError(f"Unexpected evaluate script: {script[:120]}")


@pytest.fixture
def browser(monkeypatch):
    monkeypatch.setattr(yb, "human_delay", lambda *a, **k: None)
    monkeypatch.setattr(yb.time, "sleep", lambda *_: None)
    b = object.__new__(yb.YouTubeBrowser)
    return b


def test_full_flow_with_elements_and_save_returns_true(browser):
    page = _FakePage()
    assert browser._do_add_endscreen(page, "vid123") is True
    assert page.save_clicks == 1
    assert page.menu_clicks == ["Suscribirse", "Vídeo"]
    assert page.picker_select_clicks == 1
    assert page.closed is True


def test_existing_elements_with_save_visible_saves(browser):
    page = _FakePage(existing_count=2, save_visible=True)
    assert browser._do_add_endscreen(page, "vid123") is True
    assert page.save_clicks == 1
    assert page.menu_clicks == []
    assert page.closed is True


def test_existing_elements_without_save_returns_true(browser):
    page = _FakePage(existing_count=2, save_visible=False)
    assert browser._do_add_endscreen(page, "vid123") is True
    assert page.save_clicks == 0
    assert page.menu_clicks == []


def test_existing_single_element_aborts_without_save(browser):
    page = _FakePage(existing_count=1, save_visible=True)
    assert browser._do_add_endscreen(page, "vid123") is False
    assert page.save_clicks == 0


@pytest.mark.parametrize(
    "state",
    [
        {"add_button_found": False},               # edit mode/add button unavailable
        {"menu_missing": {"Suscribirse"}},         # subscribe menu item missing
        {"menu_missing": {"Vídeo"}},               # video menu item missing
        {"dialog_present": False},                 # video picker never opened
        {"picker_option_count": 0},                # picker has no options
        {"picker_select_ok": False},               # option click failed
        {"dynamic_elements": False},               # elements never appeared
    ],
)
def test_failed_step_aborts_and_does_not_save(browser, state):
    page = _FakePage(**state)
    assert browser._do_add_endscreen(page, "vid123") is False
    assert page.save_clicks == 0
    assert page.closed is True


def test_save_unavailable_aborts(browser):
    page = _FakePage(save_visible=False)
    assert browser._do_add_endscreen(page, "vid123") is False
    assert page.save_clicks == 0
    assert page.closed is True


def test_no_save_confirmation_returns_false(browser):
    page = _FakePage(configured_confirm="")
    assert browser._do_add_endscreen(page, "vid123") is False
    assert page.save_clicks == 1
    assert page.closed is True


def test_save_elements_disappear_after_save_returns_false(browser):
    page = _FakePage()
    # After save, elements vanish -> persistence check must fail.
    orig_eval = page.evaluate

    def evaluate(script, arg=None):
        if "/* es:check-existing */" in script and page.save_clicks > 0:
            return 0
        return orig_eval(script, arg)

    page.evaluate = evaluate
    assert browser._do_add_endscreen(page, "vid123") is False
    assert page.save_clicks == 1


def test_helpers_return_booleans(browser):
    page = _FakePage(add_button_found=False, menu_missing={"Vídeo"},
                     dialog_present=False)
    assert browser._click_add_button(page) is False
    assert browser._click_menu_item(page, "Vídeo") is False
    assert browser._handle_video_picker(page) is False
    assert browser._has_save_button(page) is True
    assert browser._enter_edit_mode(page) is False
