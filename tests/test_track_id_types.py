"""Track ids come back from D-Bus as strings ("3"); the calls that check a track id take them as given.

Before the fix get_clips_on_track("3") returned [] without an error, because the id was looked up in
a set of ints: live_smoke row 18 read an empty timeline right after an apply placed five clips."""

from kdenlive_api.dbus_client import KdenliveDBus

TRACKS = [{"id": "4", "name": "V2"}, {"id": "3", "name": "V1"}, {"id": "2", "name": "A1"}, {"id": "1", "name": "A2"}]


class Fake(KdenliveDBus):
    def __init__(self):
        self.calls = []

    def _call(self, method, *args):
        self.calls.append((method, args))
        return {
            "scriptGetAllTracksInfo": TRACKS,
            "scriptGetClipsOnTrack": [{"id": "7", "binId": "5"}],
            "scriptInsertClip": "7",
            "scriptInsertClipsSequentially": ["7", "8"],
            "scriptMoveClip": True,
        }[method]


def sent(fake, method):
    return [args for m, args in fake.calls if m == method]


def test_a_string_track_id_reads_the_track():
    c = Fake()
    assert c.get_clips_on_track("3") == [{"id": "7", "binId": "5"}]
    assert sent(c, "scriptGetClipsOnTrack") == [(3,)]


def test_a_string_track_id_inserts_and_moves():
    c = Fake()
    assert c.insert_clip("5", "3", 0) == 7
    assert c.insert_clips_sequentially(["5", "6"], "3", 0) == [7, 8]
    assert c.move_clip(7, "4", 10) is True
    assert sent(c, "scriptInsertClip") == [("5", 3, 0)]
    assert sent(c, "scriptInsertClipsSequentially") == [(["5", "6"], 3, 0)]
    assert sent(c, "scriptMoveClip") == [(7, 4, 10)]


def test_an_unknown_track_id_is_still_refused_without_a_call():
    c = Fake()
    assert c.get_clips_on_track("9") == []
    assert c.get_clips_on_track("V1") == []
    assert c.insert_clip("5", 9, 0) == -1
    assert c.move_clip(7, "x", 0) is False
    assert not sent(c, "scriptGetClipsOnTrack") and not sent(c, "scriptInsertClip") and not sent(c, "scriptMoveClip")
