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


class _Done:
    def __init__(self, stdout):
        self.stdout = stdout


def _fake_powershell(dialogs_json):
    def run(args, **kwargs):
        script = args[-1]
        if "Win32_Process" in script:
            return _Done("python.exe -m some_tool --flag\n")
        return _Done(dialogs_json)
    return run


def test_each_look_appends_one_log_line(monkeypatch, tmp_path):
    import json
    log = tmp_path / "logs" / "dialogs.log"
    monkeypatch.setenv(dialogs.LOG_ENV, str(log))
    monkeypatch.setattr(dialogs.sys, "platform", "win32")
    monkeypatch.setattr(dialogs, "_parent", None)
    found = [{"title": "File Recovery", "text": "Restore?", "buttons": ["Yes", "No"], "pressed": "No"}]
    monkeypatch.setattr(dialogs.subprocess, "run", _fake_powershell(json.dumps(found)))
    assert dialogs.dismiss_known() == found
    assert dialogs.list_dialogs() == found
    lines = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert [x["mode"] for x in lines] == ["press", "list"]
    first = lines[0]
    assert first["pid"] > 0 and first["time"] and first["command"]
    assert first["parent"].endswith("python.exe -m some_tool --flag")
    assert first["found"] == [{"title": "File Recovery", "buttons": ["Yes", "No"], "pressed": "No"}]


def test_a_look_that_finds_nothing_is_logged_too(monkeypatch, tmp_path):
    import json
    log = tmp_path / "dialogs.log"
    monkeypatch.setenv(dialogs.LOG_ENV, str(log))
    monkeypatch.setattr(dialogs.sys, "platform", "win32")
    monkeypatch.setattr(dialogs, "_parent", None)
    monkeypatch.setattr(dialogs.subprocess, "run", _fake_powershell(""))
    assert dialogs.dismiss_known() == []
    (line,) = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert line["mode"] == "press" and line["found"] == [] and "error" not in line


def test_an_empty_log_variable_switches_the_log_off(monkeypatch, tmp_path):
    monkeypatch.setenv(dialogs.LOG_ENV, "")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert dialogs.log_path() is None
    monkeypatch.delenv(dialogs.LOG_ENV)
    assert dialogs.log_path() == str(tmp_path / "kdenlive-api" / "dialogs.log")


def test_a_full_log_moves_aside(monkeypatch, tmp_path):
    log = tmp_path / "dialogs.log"
    log.write_text("x" * 50, encoding="utf-8")
    monkeypatch.setenv(dialogs.LOG_ENV, str(log))
    monkeypatch.setattr(dialogs, "LOG_MAX_BYTES", 10)
    monkeypatch.setattr(dialogs, "_parent", "1 parent")
    dialogs._log(False, [])
    assert (tmp_path / "dialogs.log.1").read_text(encoding="utf-8") == "x" * 50
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1
