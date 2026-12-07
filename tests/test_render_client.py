"""Client side of the render queue calls (scriptStartRender, scriptGetRenderJobs, scriptAbortRenderJob)."""

import pytest

from kdenlive_api.dbus_client import KdenliveDBus, RenderError


class Fake(KdenliveDBus):
    """KdenliveDBus with _call answered from a script of replies (no D-Bus)."""

    def __init__(self, replies):
        self.calls = []
        self.replies = replies

    def _call(self, method, *args):
        self.calls.append((method, args))
        r = self.replies[method]
        return r(*args) if callable(r) else r


def test_render_sends_range_overwrite_and_params():
    c = Fake({"scriptStartRender": {"ok": True, "output": "F:/x/a.mp4", "warning": ""}})
    assert c.render("MP4-H264/AAC", "F:/x/a.mp4", 10, 60, overwrite=True, params={"crf": 18}) == \
        {"output": "F:/x/a.mp4", "warning": ""}
    assert c.calls == [("scriptStartRender", ("MP4-H264/AAC", "F:/x/a.mp4", 10, 60, True, ["crf"], ["18"]))]


def test_render_whole_project_sends_minus_one():
    c = Fake({"scriptStartRender": {"ok": True, "output": "F:/x/a.mp4"}})
    c.render("p", "F:/x/a.mp4")
    assert c.calls[0][1][2:5] == (-1, -1, False)


def test_render_refusal_raises_with_kdenlive_reason():
    c = Fake({"scriptStartRender": {"ok": False, "error": "the output file exists (pass overwrite=true to replace it): F:/x/a.mp4"}})
    with pytest.raises(RenderError, match="overwrite=true"):
        c.render("p", "F:/x/a.mp4")
    assert c.render_with_params("F:/x/a.mp4", "p") is False


def test_jobs_are_typed():
    c = Fake({"scriptGetRenderJobs": [{"path": "F:/x/a.mp4", "state": "running", "progress": "42", "seconds": "1.5"}]})
    job = c.get_render_jobs()[0]
    assert job["progress"] == 42 and job["seconds"] == 1.5 and job["state"] == "running"


def test_presets_are_maps():
    c = Fake({"scriptGetRenderPresets": [{"name": "MP4-H264/AAC", "group": "Generic", "extension": "mp4",
                                          "editable": False, "error": ""}]})
    assert c.get_render_presets() == [{"name": "MP4-H264/AAC", "group": "Generic", "extension": "mp4",
                                       "editable": False, "error": ""}]


def test_wait_for_render_polls_until_final_state(monkeypatch):
    states = iter(["waiting", "running", "finished"])
    c = Fake({"scriptGetRenderJobs": lambda: [{"path": "F:/x/a.mp4", "state": next(states), "progress": 0}]})
    sleeps = []
    monkeypatch.setattr("kdenlive_api.dbus_client.time.sleep", sleeps.append)
    assert c.wait_for_render("F:\\x\\A.mp4", poll=0.1)["state"] == "finished"
    assert sleeps == [0.5, 0.5]  # never more often than every 0.5 s


def test_wait_for_render_without_job_raises():
    c = Fake({"scriptGetRenderJobs": []})
    with pytest.raises(RenderError, match="no render job"):
        c.wait_for_render("F:/x/a.mp4")


def test_abort_refusal_raises():
    c = Fake({"scriptAbortRenderJob": {"ok": False, "error": "no render job writes F:/x/a.mp4"}})
    with pytest.raises(RenderError, match="no render job"):
        c.abort_render("F:/x/a.mp4")
    assert c.abort_render_job("F:/x/a.mp4") is False


# -- new_project / open_project with unsaved changes (scriptNewProjectEx, scriptOpenProjectEx) -----------

from kdenlive_api.dbus_client import ProjectRefused  # noqa: E402


def test_new_project_refused_with_unsaved_changes():
    c = Fake({"scriptNewProjectEx": {"ok": False, "error": "refused: unsaved changes"}})
    with pytest.raises(ProjectRefused, match="refused: unsaved changes"):
        c.new_project("x")
    assert c.calls == [("scriptNewProjectEx", (False,))]


def test_new_project_discard_is_sent_and_untitled_named():
    c = Fake({"scriptNewProjectEx": {"ok": True, "error": "", "name": ""}})
    assert c.new_project(discard=True) == "untitled"
    assert c.calls == [("scriptNewProjectEx", (True,))]


def test_open_project_refusal_and_discard():
    c = Fake({"scriptOpenProjectEx": lambda path, discard: {"ok": discard, "error": "" if discard else "refused: unsaved changes"}})
    with pytest.raises(ProjectRefused, match="unsaved"):
        c.open_project("F:/p.kdenlive")
    assert c.open_project("F:/p.kdenlive", discard=True) is True
