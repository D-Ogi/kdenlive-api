"""Find widgets in a ``KdenliveDBus.ui_tree()`` list and take panel screenshots, for UI parity checks.

A tree is a list of widget dicts (path, class, name, text, tip, checked, current, x, y, w, h), parents first.
Find a widget by what a person sees or what the code names it (objectName, class plus the label on its row),
not by its path: paths change when a panel gets another widget. Needs fork scripting contract 6.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path


def _matches(w: dict, name, cls, text, tip, current, under) -> bool:
    return ((name is None or w.get("name") == name) and (cls is None or w.get("class") == cls)
            and (text is None or w.get("text") == text) and (tip is None or w.get("tip") == tip)
            and (current is None or w.get("current") == current)
            and (under is None or w["path"].startswith(under.rstrip("/") + "/")))


def find_all(tree: list[dict], *, name: str | None = None, cls: str | None = None, text: str | None = None,
             tip: str | None = None, current: str | None = None, under: str | None = None) -> list[dict]:
    """Every widget that matches all the given fields exactly; ``under`` is the path of an ancestor."""
    return [w for w in tree if _matches(w, name, cls, text, tip, current, under)]


def find(tree: list[dict], **fields) -> dict | None:
    """The first widget that matches all the given fields (see find_all), or None."""
    found = find_all(tree, **fields)
    return found[0] if found else None


def _related(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def collapsed(tree: list[dict]) -> set[str]:
    """Paths of the widgets inside an ancestor of zero width or height (a collapsed frame such as an effect's
    zone row): Qt reports them visible, but nobody sees them."""
    zero = [w["path"] for w in tree if not w.get("w") or not w.get("h")]
    return {w["path"] for w in tree if any(w["path"] == z or w["path"].startswith(z + "/") for z in zero)}


def beside(tree: list[dict], label: str, cls: str | None = None, under: str | None = None) -> dict | None:
    """The widget on the same row as the label whose text is ``label`` (a trailing ":" is ignored on both
    sides), nearest to it horizontally; with ``cls``, only widgets of that class. For forms where the label
    and the field are siblings in a grid (mix Duration, effect parameters, fade Duration). Widgets inside a
    collapsed ancestor are left out."""
    want = label.rstrip(":").strip()
    hidden = collapsed(tree)
    tree = [w for w in tree if w["path"] not in hidden]
    labels = [w for w in tree if w.get("class") in ("QLabel", "KSqueezedTextLabel", "QCheckBox")
              and str(w.get("text", "")).rstrip(":").strip() == want
              and (under is None or w["path"].startswith(under.rstrip("/") + "/"))]
    best, best_gap = None, None
    for lab in labels:
        top, bottom = lab["y"], lab["y"] + lab["h"]
        for w in tree:
            if (cls is not None and w.get("class") != cls) or _related(w["path"], lab["path"]):
                continue
            if under is not None and not w["path"].startswith(under.rstrip("/") + "/"):
                continue
            if w["y"] >= bottom or w["y"] + w["h"] <= top:
                continue  # not on the label's row
            gap = max(w["x"] - (lab["x"] + lab["w"]), lab["x"] - (w["x"] + w["w"]), 0)
            if best_gap is None or gap < best_gap:
                best, best_gap = w, gap
    return best


_NUMBER = re.compile(r"[-+]?\d+(?:[.,]\d+)?")


def number(text: str) -> float | None:
    """The first number in a widget text, decimal comma or point ("51,020408%" -> 51.020408), or None."""
    m = _NUMBER.search(str(text or ""))
    return float(m.group(0).replace(",", ".")) if m else None


def timecode_frames(text: str, fps: float) -> int | None:
    """Frames of a "HH:MM:SS:FF" (or "HH:MM:SS.FF") timecode at ``fps``, or None."""
    m = re.fullmatch(r"\s*(\d+):(\d+):(\d+)[:.;](\d+)\s*", str(text or ""))
    if not m:
        return None
    h, mi, s, f = (int(g) for g in m.groups())
    return int(round((h * 3600 + mi * 60 + s) * fps)) + f


def panel_shot(client, panel: str, out_path: str | os.PathLike, max_width: int = 0) -> str:
    """Save a PNG of one panel (a dock's objectName) cut from a window capture at full resolution; with
    ``max_width``, scaled down to at most that width. Returns the path, or "" when the panel is not visible
    or the capture failed. Needs Pillow."""
    from PIL import Image

    panels = client.get_panel_geometries()
    main = next((p for p in panels if p.get("name") == "main_window"), None)
    box = next((p for p in panels if p.get("name") == panel and p.get("visible")), None)
    if not main or not box or main.get("width", 0) <= 0:
        return ""
    fd, full = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        if not client.capture_window(0, full):
            return ""
        with Image.open(full) as img:
            sx, sy = img.size[0] / main["width"], img.size[1] / main["height"]
            left, top = int(box["x"] * sx), int(box["y"] * sy)
            right, bottom = int((box["x"] + box["width"]) * sx), int((box["y"] + box["height"]) * sy)
            crop = img.crop((max(0, left), max(0, top), min(img.size[0], right), min(img.size[1], bottom)))
        if max_width and crop.size[0] > max_width:
            crop = crop.resize((max_width, max(1, round(crop.size[1] * max_width / crop.size[0]))))
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        crop.save(out)
        return out.as_posix()
    finally:
        try:
            os.remove(full)
        except OSError:
            pass
