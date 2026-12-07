"""Live check of the render queue calls on the running Kdenlive (fork scripting contract 5).

    python scripts/live_render.py [output folder]     (default F:/kdenlive-work/tmp/render-live)

Builds a 4 s project (red colour clip with a tone-free audio track is not needed: the preset decides the
streams), renders it through Kdenlive's own job queue, and checks:
 1. the job appears in get_render_jobs() and finishes; the project gets no undo step and stays clean;
 2. ffprobe: duration, frame size and fps of the project, an audio stream (preset with audio);
 3. one pixel of the middle frame is the clip colour;
 4. a second render to the same file without overwrite is refused with a readable reason, nothing queued;
    with overwrite=True it runs;
 5. a long render (a 2 minute clip added for this step, undone after it) aborted with abort_render() ends as "aborted";
 6. refusals: unknown preset, missing folder, relative path, bad range.
CHANGES THE OPEN PROJECT: makes a new scratch project first (saved under F:/kdenlive-work/gui-test).
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from kdenlive_api import dialogs
from kdenlive_api.dbus_client import KdenliveDBus, RenderError

CRAFT_BIN = Path("F:/CraftRoot/bin")


def ffprobe(path: Path) -> dict:
    exe = CRAFT_BIN / "ffprobe.exe"
    r = subprocess.run([str(exe), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=60)
    return json.loads(r.stdout or "{}")


def pixel(path: Path, second: float) -> tuple[int, int, int]:
    exe = CRAFT_BIN / "ffmpeg.exe"
    r = subprocess.run([str(exe), "-v", "error", "-ss", str(second), "-i", str(path), "-frames:v", "1",
                        "-vf", "crop=2:2:iw/2:ih/2", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                       capture_output=True, timeout=60)
    b = r.stdout[:3]
    return (b[0], b[1], b[2]) if len(b) == 3 else (-1, -1, -1)


def main() -> int:
    out_dir = Path(sys.argv[1] if len(sys.argv) > 1 else "F:/kdenlive-work/tmp/render-live")
    out_dir.mkdir(parents=True, exist_ok=True)
    c = KdenliveDBus()
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        results.append((name, bool(ok), detail))

    c.save_project()
    c.new_project("render-live")
    time.sleep(4)
    dialogs.dismiss_known()
    c.save_project_as("F:/kdenlive-work/gui-test/render-live.kdenlive")
    fps = float(c.get_project_fps())
    frames = int(round(4 * fps))
    bin_id = c.create_color_clip("red", "#ff0000", frames)
    time.sleep(1)
    tracks = {t.get("name"): int(t["id"]) for t in c._call("scriptGetAllTracksInfo")}
    c._call("scriptInsertClip", f"V{bin_id}/0/{frames - 1}", tracks["V1"], 0)
    c.save_project()
    undo0 = c.get_undo_state()

    presets = c.get_render_presets()
    names = [p["name"] for p in presets]
    preset = next((n for n in names if n.startswith("MP4-H264/AAC")), None) or \
        next(p["name"] for p in presets if p["extension"] == "mp4" and not p["error"])
    check("presets", len(presets) > 3 and all({"name", "group", "extension", "editable"} <= set(p) for p in presets),
          f"{len(presets)} presets, using {preset!r}")

    target = out_dir / "red4s.mp4"
    if target.exists():
        target.unlink()
    t0 = time.monotonic()
    started = c.render(preset, str(target))
    job = c.wait_for_render(str(target), timeout=180)
    secs = time.monotonic() - t0
    undo1 = c.get_undo_state()
    check("render finishes", job["state"] == "finished" and target.exists(),
          f"{job['state']} {job['progress']}% in {secs:.1f} s, output {started['output']}, warning {started['warning']!r}")
    check("project untouched", undo1["index"] == undo0["index"] and undo1["count"] == undo0["count"] and undo1["clean"]
          and not undo0["modified"] and not undo1["modified"],
          f"undo before {undo0}, after {undo1}")

    info = ffprobe(target)
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    a = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    num, den = (v.get("r_frame_rate") or "0/1").split("/")
    dur = float(info.get("format", {}).get("duration", 0))
    pw, ph = c.get_project_resolution_width(), c.get_project_resolution_height()
    check("ffprobe", abs(dur - 4.0) < 0.1 and abs(float(num) / float(den) - fps) < 0.01
          and (v.get("width"), v.get("height")) == (pw, ph) and len(a) == 1,
          f"duration {dur:.3f} s, {v.get('width')}x{v.get('height')} (project {pw}x{ph}), {num}/{den} fps "
          f"(project {fps}), audio streams {len(a)}")
    px = pixel(target, 2.0)
    check("pixel", px[0] > 230 and px[1] < 25 and px[2] < 25, f"middle pixel at 2 s {px}")

    jobs_before = len(c.get_render_jobs())
    mtime = target.stat().st_mtime
    try:
        c.render(preset, str(target))
        refused = ""
    except RenderError as e:
        refused = str(e)
    check("no overwrite without flag", "overwrite" in refused and len(c.get_render_jobs()) == jobs_before
          and target.stat().st_mtime == mtime, f"refused: {refused!r}")
    c.render(preset, str(target), in_point=0, out_point=int(fps), overwrite=True)
    job = c.wait_for_render(str(target), timeout=120)
    dur2 = float(ffprobe(target).get("format", {}).get("duration", 0))
    check("overwrite=True and range", job["state"] == "finished" and abs(dur2 - 1.0) < 0.1,
          f"{job['state']}, duration {dur2:.3f} s for frames 0..{int(fps)}")

    slow = out_dir / "abort.mp4"
    if slow.exists():
        slow.unlink()
    # A job long enough for the abort to reach it while it runs: the 4 s project renders in about 2 s, and an
    # abort that comes while the render process is finishing loses (as the Render window's Abort button).
    # Two minutes of video after the red clip, undone after this step.
    before_long = c.get_undo_state()["index"]
    long_bin = c.create_color_clip("abort-long", "#00ff00", int(120 * fps))
    time.sleep(1)
    c._call("scriptInsertClip", f"V{long_bin}", tracks["V1"], frames)
    c.render(preset, str(slow), params={"preset": "placebo", "crf": "0"})
    state, end = "", time.monotonic() + 60
    while time.monotonic() < end:
        state = (c.find_render_job(str(slow)) or {}).get("state", "")
        if state == "running":
            break
        time.sleep(0.5)
    c.abort_render(str(slow))
    job = c.wait_for_render(str(slow), timeout=60)
    check("abort", job["state"] == "aborted", f"state before abort {state!r}, after {job['state']!r}, message {job.get('message')!r}")
    try:
        c.abort_render(str(slow))
        again = ""
    except RenderError as e:
        again = str(e)
    check("abort of a finished job refused", bool(again), repr(again))
    c.undo(c.get_undo_state()["index"] - before_long)

    for name, args in [("unknown preset", ("no such preset", str(out_dir / "x.mp4"))),
                       ("missing folder", (preset, str(out_dir / "no-such-folder" / "x.mp4"))),
                       ("relative path", (preset, "x.mp4")),
                       ("bad range", (preset, str(out_dir / "x.mp4"), 50, 10))]:
        try:
            c.render(*args)
            msg = ""
        except RenderError as e:
            msg = str(e)
        check(f"refusal: {name}", bool(msg), repr(msg))
    undo2 = c.get_undo_state()
    check("project still untouched", undo2["index"] == undo0["index"] and undo2["clean"] and not undo2["modified"], f"undo {undo2}")
    left = dialogs.dismiss_known()
    check("no window", not left, f"dialogs seen: {left}")

    for name, ok, detail in results:
        print(("PASS " if ok else "FAIL ") + name + ": " + detail)
    print(f"{sum(ok for _, ok, _ in results)} of {len(results)} passed")
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
