"""Dialog guard: policy and plumbing (no GUI needed)."""

import threading
import time

from kdenlive_api import dialogs


def test_policy_never_presses_a_forbidden_button():
    assert not dialogs.FORBIDDEN_BUTTONS & set(dialogs.SAFE_BUTTONS.values())


def test_known_policy_entries():
    assert dialogs.SAFE_BUTTONS["Project Already Opened"] == "Cancel"
    assert dialogs.SAFE_BUTTONS["File Recovery"] == "No"


def test_guard_stays_quiet_for_fast_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(dialogs, "dismiss_known", lambda: calls.append(1) or [])
    monkeypatch.setattr(dialogs.sys, "platform", "win32")
    with dialogs.dialog_guard(delay=0.5, interval=0.1):
        pass
    time.sleep(0.7)
    assert calls == []


def test_guard_polls_while_a_call_blocks(monkeypatch):
    calls = []
    monkeypatch.setattr(dialogs, "dismiss_known", lambda: calls.append(1) or [])
    monkeypatch.setattr(dialogs.sys, "platform", "win32")
    with dialogs.dialog_guard(delay=0.1, interval=0.1):
        time.sleep(0.6)
    n = len(calls)
    assert n >= 2
    time.sleep(0.4)
    assert len(calls) == n  # stops with the call


def test_guard_can_be_switched_off(monkeypatch):
    calls = []
    monkeypatch.setattr(dialogs, "dismiss_known", lambda: calls.append(1) or [])
    monkeypatch.setattr(dialogs.sys, "platform", "win32")
    monkeypatch.setenv("KDENLIVE_NO_DIALOG_GUARD", "1")
    with dialogs.dialog_guard(delay=0.0, interval=0.05):
        time.sleep(0.3)
    assert calls == []


def test_write_and_overwrite_buttons_are_forbidden():
    for name in ("Save", "Overwrite", "Replace", "Open Anyway", "Reset Configuration", "Discard", "Delete"):
        assert name in dialogs.FORBIDDEN_BUTTONS
    assert not dialogs.FORBIDDEN_BUTTONS & set(dialogs.SAFE_BUTTONS.values())


def test_file_dialogs_are_closed_not_answered():
    for title in ("Save As", "Zapisywanie jako", "Open", "Otwieranie"):
        assert dialogs.SAFE_BUTTONS[title] == dialogs.CLOSE
    assert dialogs.CLOSE not in dialogs.FORBIDDEN_BUTTONS


def test_save_changes_question_is_cancelled_not_answered():
    rules = {(title, text): button for title, text, button in dialogs.TEXT_RULES}
    assert rules[("Warning", "Do you want to save your changes")] == "Cancel"
    assert not {"Save", "Do Not Save"} & {b for _, _, b in dialogs.TEXT_RULES}
