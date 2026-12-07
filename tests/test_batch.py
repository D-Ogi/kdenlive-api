"""JSON transport (kdenlive_api.batch) without Kdenlive."""

import json
import os

import pytest

from kdenlive_api import batch


def test_request_is_one_ascii_line_and_keeps_newlines():
    text = batch.encode_request([("scriptAddSubtitle", (200, 250, "pierwsza linia\nżółć", 0))], label="apply")
    assert "\n" not in text and text.isascii()
    body = json.loads(text)
    assert body == {"calls": [{"method": "scriptAddSubtitle", "args": [200, 250, "pierwsza linia\nżółć", 0]}],
                    "label": "apply"}


def test_stop_on_error_is_sent_only_when_off():
    assert "stop_on_error" not in batch.encode_request([("scriptUndo", (1,))])
    assert json.loads(batch.encode_request([], stop_on_error=False))["stop_on_error"] is False


def test_long_request_goes_in_a_file():
    text = batch.encode_request([("scriptSetTitleXml", ("1", "x" * 40000))])
    arg, tmp = batch.argument_for(text)
    try:
        assert arg.startswith("@") and tmp and open(tmp, encoding="utf-8").read() == text
    finally:
        os.unlink(tmp)
    assert batch.argument_for("{}") == ("{}", None)


def test_single_value_and_errors():
    ok = batch.decode_reply('{"ok":true,"results":[{"index":0,"method":"scriptGetSubtitles","ok":true,'
                            r'"value":[{"text":"Cze\u015b\u0107,\n\u015bwiecie","startFrame":75}]}]}')
    assert batch.single_value(ok, "scriptGetSubtitles") == [{"text": "Cześć,\nświecie", "startFrame": 75}]
    bad = batch.decode_reply('{"ok":false,"results":[{"index":0,"method":"scriptMoveClip","ok":false,'
                             '"error":"expected an integer","arg":1}]}')
    with pytest.raises(batch.BatchCallError, match="argument 1"):
        batch.single_value(bad, "scriptMoveClip")
    with pytest.raises(ValueError):
        batch.decode_reply("Error: org.freedesktop.DBus.Error.UnknownMethod")


def test_legacy_shape_matches_the_text_parser():
    assert batch.legacy_shape(True) is True and batch.legacy_shape(False) is False
    assert batch.legacy_shape(5) == "5" and batch.legacy_shape(25.0) == "25" and batch.legacy_shape(0.5) == "0.5"
    assert batch.legacy_shape(None) == ""
    assert batch.legacy_shape({"isInGroup": True, "id": 7, "members": [{"id": 5}]}) == \
        {"isInGroup": "true", "id": "7", "members": [{"id": "5"}]}
    assert batch.legacy_shape(["a\nb"]) == ["a\nb"]


def test_reply_text_from_both_tools():
    line = '{"ok":true,"results":[{"index":0,"method":"m","ok":true,"value":"a \\"q\\" b"}]}'
    dbus_send = ('method return time=1 sender=:1.1 -> destination=:1.2 serial=3 reply_serial=2\n'
                 '   string "' + line + '"\n')
    assert batch.reply_text(dbus_send) == line
    assert batch.reply_text(line + "\n") == line
    assert batch.single_value(batch.decode_reply(batch.reply_text(dbus_send)), "m") == 'a "q" b'


def test_refs_and_expect_are_encoded():
    text = batch.encode_request([
        ("scriptInsertClip", ("4", 3, 100), {"not": [-1]}),
        {"method": "scriptAddClipEffect", "args": [batch.ref(0), "brightness", [], []]},
        ("scriptGetTimelineClipInfo", (batch.ref(0),), {"equals": {"position": 100}}),
        ("scriptGetClipsOnTrack", (3,)),
        ("scriptMoveClip", (batch.ref(3, item=-1, key="id"), 3, 0)),
    ], label="one step")
    calls = json.loads(text)["calls"]
    assert calls[0]["expect"] == {"not": [-1]} and "expect" not in calls[1]
    assert calls[1]["args"][0] == {"$ref": 0}
    assert calls[2]["expect"] == {"equals": {"position": 100}}
    assert calls[4]["args"][0] == {"$ref": 3, "key": "id", "index": -1}


def test_batch_result_list():
    r = batch.BatchResult({"ok": False, "rolled_back": True, "results": [
        {"index": 0, "method": "a", "ok": True, "value": 5},
        {"index": 1, "method": "b", "ok": False, "error": "expect failed: got 4"}]})
    assert r.ok is False and r.rolled_back is True and len(r) == 2 and r[0]["value"] == 5
    with pytest.raises(batch.BatchCallError, match="expect failed"):
        r.values()
    assert batch.BatchResult({"ok": True, "results": [{"ok": True, "value": [1]}]}).values() == [[1]]
