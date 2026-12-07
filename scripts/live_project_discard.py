"""Live check: new_project / open_project with unsaved changes (fork scripting contract 5).

    python scripts/live_project_discard.py

Wanted: with unsaved changes both calls raise ProjectRefused("refused: unsaved changes") at once (no window,
no timeout) and the project stays as it was; discard=True drops the changes without any window; a missing file
is a readable refusal. Uses scratch projects in F:/kdenlive-work/gui-test. DROPS UNSAVED CHANGES of the open
project only through its own steps: it saves the open project first and stops if that is not possible.
"""

from __future__ import annotations

import sys
import time

from kdenlive_api import dialogs
from kdenlive_api.dbus_client import KdenliveDBus, ProjectRefused

A = "F:/kdenlive-work/gui-test/discard-a.kdenlive"
B = "F:/kdenlive-work/gui-test/discard-b.kdenlive"


def main() -> int:
    c = KdenliveDBus()
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        results.append((name, bool(ok), detail))

    def refused(fn, *args, **kw) -> tuple[str, float]:
        t = time.monotonic()
        try:
            fn(*args, **kw)
            return "", time.monotonic() - t
        except ProjectRefused as e:
            return str(e), time.monotonic() - t

    if not c.save_project():
        print("the open project is untitled or could not be saved: save it first")
        return 2
    c.new_project()
    c.save_project_as(B)
    c.new_project()
    c.save_project_as(A)
    bins0 = len(c.get_all_clip_ids())
    c.create_color_clip("unsaved", "#00ff00", 25)
    time.sleep(1)

    msg, secs = refused(c.new_project)
    check("new_project refused", msg == "refused: unsaved changes" and secs < 3 and c.get_project_path().endswith("discard-a.kdenlive"),
          f"{msg!r} in {secs:.2f} s, project {c.get_project_path()}")
    msg, secs = refused(c.open_project, B)
    check("open_project refused", msg == "refused: unsaved changes" and c.get_project_path().endswith("discard-a.kdenlive"),
          f"{msg!r} in {secs:.2f} s")
    check("no window after refusals", not dialogs.dismiss_known(), "")

    msg, _ = refused(c.open_project, A, discard=True)
    time.sleep(2)
    bins = len(c.get_all_clip_ids())
    check("open same file with discard reloads it", not msg and bins == bins0 and c.get_project_path().endswith("discard-a.kdenlive"),
          f"error {msg!r}; bin clips {bins} (saved file has {bins0})")

    c.create_color_clip("unsaved2", "#0000ff", 25)
    time.sleep(1)
    msg, _ = refused(c.open_project, B, discard=True)
    time.sleep(2)
    check("open other file with discard", not msg and c.get_project_path().endswith("discard-b.kdenlive"), f"error {msg!r}, project {c.get_project_path()}")

    c.create_color_clip("unsaved3", "#0000ff", 25)
    time.sleep(1)
    msg, _ = refused(c.new_project, discard=True)
    time.sleep(2)
    check("new_project with discard", not msg and not c.get_project_path().endswith("discard-b.kdenlive"),
          f"error {msg!r}, project {c.get_project_path()!r}")
    msg, _ = refused(c.open_project, "F:/kdenlive-work/gui-test/no-such-project.kdenlive")
    check("missing file refused", "does not exist" in msg, repr(msg))
    check("no window at the end", not dialogs.dismiss_known(), "")

    for name, ok, detail in results:
        print(("PASS " if ok else "FAIL ") + name + ": " + detail)
    print(f"{sum(ok for _, ok, _ in results)} of {len(results)} passed")
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
