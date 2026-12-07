"""UI parity helpers: the ui_* client calls (scriptUi*, contract 6) and the finders in kdenlive_api.ui."""

import json

import pytest

from kdenlive_api import ui
from kdenlive_api.dbus_client import KdenliveDBus, UiError


class Fake(KdenliveDBus):
    """KdenliveDBus with _call answered from a script of replies (no D-Bus)."""

    def __init__(self, replies):
        self.calls = []
        self.replies = replies

    def _call(self, method, *args):
        self.calls.append((method, args))
        r = self.replies[method]
        return r(*args) if callable(r) else r


# The effect panel of a brightness effect as scriptUiTree reads it (cut down), and a mix panel row.
TREE = [
    {"path": "0/2/0/3/7", "class": "QToolButton", "text": "Keyframe interpolation", "tip": "Keyframe interpolation",
     "current": "Cubic In", "x": 183, "y": 120, "w": 28, "h": 28},
    {"path": "0/2/0/5/0", "class": "DragValue", "name": "0", "x": 60, "y": 156, "w": 326, "h": 22},
    {"path": "0/2/0/5/0/0", "class": "CustomLabel", "name": "draggLabel", "text": "60", "x": 60, "y": 156, "w": 270, "h": 22},
    {"path": "0/2/0/5/0/1", "class": "MySpinBox", "name": "dragBox", "text": "60", "x": 332, "y": 156, "w": 54, "h": 22},
    {"path": "0/2/0/6", "class": "QLabel", "text": "Intensity", "x": 9, "y": 156, "w": 45, "h": 22},
    {"path": "0/2/1/1", "class": "TimecodeDisplay", "text": "00:00:00:20", "x": 90, "y": 300, "w": 100, "h": 24},
    {"path": "0/2/1/17", "class": "QLabel", "text": "Duration:", "x": 5, "y": 302, "w": 60, "h": 20},
    {"path": "0/2/1/19/1", "class": "QSlider", "text": "10", "x": 90, "y": 340, "w": 100, "h": 20},
    {"path": "0/2/1/18", "class": "QLabel", "text": "Position:", "x": 5, "y": 340, "w": 60, "h": 20},
]


def test_ui_tree_parses_json_and_raises_for_an_unknown_panel():
    c = Fake({"scriptUiTree": json.dumps(TREE)})
    assert c.ui_tree("effect_stack") == TREE
    assert c.calls == [("scriptUiTree", ("effect_stack",))]
    c = Fake({"scriptUiTree": '{"error":"no panel nope"}'})
    with pytest.raises(UiError, match="no panel nope"):
        c.ui_tree("nope")


def test_ui_calls_send_arguments_and_raise_kdenlive_reason():
    c = Fake({"scriptUiType": {"ok": "true", "text": "75", "class": "MySpinBox"},
              "scriptUiClick": {"ok": "false", "error": "the widget at 0/1 is disabled"},
              "scriptUiTriggerAction": {"ok": "false", "error": "no action X; the widget has: Linear, Cubic In"},
              "scriptUiShowPanel": "true"})
    assert c.ui_type("effect_stack", "0/2", "75") == {"ok": True, "text": "75", "class": "MySpinBox"}
    assert c.calls[0] == ("scriptUiType", ("effect_stack", "0/2", "75", True))
    with pytest.raises(UiError, match="disabled"):
        c.ui_click("effect_stack", "0/1")
    with pytest.raises(UiError, match="Cubic In"):
        c.ui_trigger_action("effect_stack", "0/2", "X")
    assert c.ui_show_panel("timeremap") is True


def test_find_by_name_class_tip_and_current():
    assert ui.find(TREE, name="dragBox")["text"] == "60"
    assert ui.find(TREE, cls="QToolButton", tip="Keyframe interpolation")["current"] == "Cubic In"
    assert ui.find(TREE, cls="QToolButton", current="Linear") is None
    assert [w["path"] for w in ui.find_all(TREE, under="0/2/0/5/0")] == ["0/2/0/5/0/0", "0/2/0/5/0/1"]


def test_beside_takes_the_field_on_the_label_row():
    assert ui.beside(TREE, "Intensity", cls="MySpinBox")["path"] == "0/2/0/5/0/1"
    assert ui.beside(TREE, "Duration", cls="TimecodeDisplay")["text"] == "00:00:00:20"
    assert ui.beside(TREE, "Position:", cls="QSlider")["text"] == "10"
    assert ui.beside(TREE, "Position", cls="TimecodeDisplay") is None  # the timecode is on another row
    assert ui.beside(TREE, "No such label") is None


def test_beside_leaves_out_a_collapsed_row():
    tree = [
        {"path": "1", "class": "QFrame", "name": "zoneFrame", "x": 3, "y": 70, "w": 389, "h": 0},
        {"path": "1/2", "class": "TimecodeDisplay", "text": "00:00:00:00", "x": 88, "y": 70, "w": 109, "h": 16},
        {"path": "2/1", "class": "TimecodeDisplay", "text": "00:00:00:08", "x": 271, "y": 76, "w": 109, "h": 20},
        {"path": "2/2", "class": "QLabel", "text": "Duration", "x": 9, "y": 76, "w": 46, "h": 20},
    ]
    assert ui.collapsed(tree) == {"1", "1/2"}
    assert ui.beside(tree, "Duration", cls="TimecodeDisplay")["text"] == "00:00:00:08"


def test_number_and_timecode():
    assert ui.number("51,020408%") == pytest.approx(51.020408)
    assert ui.number("-100%") == -100
    assert ui.number("") is None
    assert ui.timecode_frames("00:00:01:05", 25) == 30
    assert ui.timecode_frames("01:00:00:00", 25) == 90000
    assert ui.timecode_frames("bad", 25) is None
