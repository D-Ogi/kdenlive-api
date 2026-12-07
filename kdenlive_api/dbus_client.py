"""Low-level D-Bus client for Kdenlive scripting interface."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from typing import Any

from kdenlive_api import batch as _batch
from kdenlive_api.dialogs import dialog_guard
import os

from kdenlive_api.constants import (
    DBUS_IFACE_SCRIPTING,
    DBUS_PATH,
    DBUS_SERVICE,
    DBUS_SERVICE_PREFIX,
)


def _get_dbus_backend():
    """Select the best available D-Bus backend."""
    # Try pydbus first (Linux, synchronous, simple)
    try:
        import pydbus
        return "pydbus"
    except ImportError:
        pass
    # Try dbus-next (async, cross-platform)
    try:
        import dbus_next
        return "dbus_next"
    except ImportError:
        pass
    # Try jeepney (pure-python, Linux)
    try:
        import jeepney
        return "jeepney"
    except ImportError:
        pass
    return None


def _find_dbus_tool(name: str) -> str | None:
    """Find a D-Bus CLI tool (dbus-send, gdbus, qdbus) in CraftRoot or PATH."""
    import os
    import shutil
    craft_root = os.environ.get("CRAFT_ROOT", r"C:\CraftRoot")
    craft_path = os.path.join(craft_root, "bin", f"{name}.exe")
    if os.path.isfile(craft_path):
        return craft_path
    craft_path2 = os.path.join(craft_root, "bin", name)
    if os.path.isfile(craft_path2):
        return craft_path2
    return shutil.which(name)


class RenderError(RuntimeError):
    """Kdenlive refused a render request or an abort; the message is Kdenlive's reason."""


class ProjectRefused(RuntimeError):
    """new_project / open_project did not happen; the message says why, e.g. "refused: unsaved changes"."""


class UiError(RuntimeError):
    """A ui_* call could not find or drive the widget; the message is Kdenlive's reason."""


class KdenliveDBus:
    """Low-level D-Bus proxy for Kdenlive scripting methods.

    Wraps the org.kde.kdenlive.scripting interface exposed by our
    patched Kdenlive build. On Linux uses pydbus; falls back to
    subprocess calls to qdbus/gdbus on other platforms.
    """

    @staticmethod
    def _result_to_dict(result) -> dict:
        """Convert a D-Bus result to a Python dict.

        Handles both native dicts (pydbus) and list-of-tuples
        (subprocess parser).
        """
        if isinstance(result, dict):
            return dict(result)
        if isinstance(result, list):
            d = {}
            for item in result:
                if isinstance(item, tuple) and len(item) == 2:
                    d[item[0]] = item[1]
                elif isinstance(item, dict):
                    d.update(item)
            return d
        return {}

    def __init__(self):
        self._backend = _get_dbus_backend()
        self._proxy = None
        self._transport: str | None = None  # "batch" or "text", decided on the first call
        self._service = self._discover_service()
        self._connect()

    def _discover_service(self) -> str:
        """Find the actual D-Bus service name (org.kde.kdenlive-{PID})."""
        dbus_send = _find_dbus_tool("dbus-send")
        if not dbus_send:
            return DBUS_SERVICE

        try:
            result = subprocess.run(
                [dbus_send, "--session",
                 "--dest=org.freedesktop.DBus",
                 "--print-reply", "/org/freedesktop/DBus",
                 "org.freedesktop.DBus.ListNames"],
                capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.splitlines():
                line = line.strip()
                # Lines look like: string "org.kde.kdenlive-12345"
                if line.startswith('string "'):
                    value = line[8:].rstrip('"')
                    if value.startswith(DBUS_SERVICE_PREFIX + "-"):
                        return value
        except (FileNotFoundError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
            pass
        return DBUS_SERVICE

    def _connect(self):
        if self._backend == "pydbus":
            import pydbus
            bus = pydbus.SessionBus()
            self._proxy = bus.get(self._service, DBUS_PATH)[DBUS_IFACE_SCRIPTING]
        elif self._backend == "dbus_next":
            # dbus_next requires async — we use sync wrapper
            self._proxy = None  # Will use _call_subprocess fallback
            self._backend = "subprocess"
        elif self._backend == "jeepney":
            self._proxy = None
            self._backend = "subprocess"
        else:
            self._backend = "subprocess"

    def _call(self, method: str, *args) -> Any:
        """Call a D-Bus method on the scripting interface.

        A modal dialog blocks the call; dialog_guard answers known dialogs
        (see dialogs.py) while the call is in flight.
        """
        with dialog_guard():
            return self._call_unguarded(method, *args)

    def batch(self, calls, label: str | None = None, stop_on_error: bool = True) -> "_batch.BatchResult":
        """Many calls in one D-Bus call (ScriptApi::scriptBatch), real JSON types in the results.

        A call is (method, args), (method, args, expect) or {"method", "args", "expect"};
        an argument kdenlive_api.batch.ref(i, key=..., item=...) takes the result of call i.
        With ``label`` the calls are one undo step, undone again when a call (or its expect)
        fails and ``stop_on_error`` is set. Returns a BatchResult: a list of per-call results
        with .ok, .rolled_back, .values(). Raises RuntimeError when Kdenlive has no scriptBatch.
        """
        with dialog_guard():
            return _batch.BatchResult(self._batch_unguarded(_batch.encode_request(calls, label, stop_on_error)))

    def _batch_unguarded(self, request: str) -> dict:
        arg, tmp = _batch.argument_for(request)
        # dbus-send first: about 30 ms a call; qdbus starts Qt and introspects first (about 60 ms)
        dbus_send = _find_dbus_tool("dbus-send")
        qdbus = _find_dbus_tool("qdbus") or "qdbus"
        try:
            for attempt in (0, 1):
                if dbus_send:
                    cmd = [dbus_send, "--session", "--print-reply", f"--dest={self._service}", DBUS_PATH,
                           f"{DBUS_IFACE_SCRIPTING}.scriptBatch", "string:" + arg]
                else:
                    cmd = [qdbus, self._service, DBUS_PATH, f"{DBUS_IFACE_SCRIPTING}.scriptBatch", arg]
                r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=120)
                if r.returncode == 0:
                    return _batch.decode_reply(_batch.reply_text(r.stdout))
                if attempt == 0:  # the service may have restarted under a new name
                    old = self._service
                    self._service = self._discover_service()
                    if self._service != old:
                        continue
                raise RuntimeError(f"scriptBatch failed (exit {r.returncode}): {(r.stderr or r.stdout).strip()[:300]}")
        finally:
            if tmp:
                os.unlink(tmp)
        raise RuntimeError("scriptBatch failed")

    def _use_batch(self) -> bool:
        """JSON transport when Kdenlive offers scriptBatch; KDENLIVE_API_TRANSPORT=text forces the old one."""
        if self._transport is None:
            if os.environ.get("KDENLIVE_API_TRANSPORT", "").lower() == "text" or self._proxy is not None:
                self._transport = "text"
            else:
                # The probe runs under the dialog guard: a modal dialog (crash splash) blocks any call.
                # Only "Kdenlive has no such method" settles on text; another failure is not cached.
                try:
                    with dialog_guard():
                        reply = self._batch_unguarded('{"calls":[]}')
                    self._transport = "batch" if "results" in reply else "text"
                except RuntimeError as exc:
                    if "UnknownMethod" in str(exc) or "No such method" in str(exc):
                        self._transport = "text"
                    else:
                        return False
                except (ValueError, OSError, subprocess.TimeoutExpired):
                    return False
        return self._transport == "batch"

    def _call_unguarded(self, method: str, *args) -> Any:
        if self._proxy is not None:
            func = getattr(self._proxy, method)
            return func(*args)
        if self._use_batch():
            reply = self._batch_unguarded(_batch.encode_request([(method, args)]))
            return _batch.legacy_shape(_batch.single_value(reply, method))
        try:
            return self._call_subprocess(method, *args)
        except (subprocess.CalledProcessError, Exception) as e:
            # Service may have restarted — try re-discovering
            old_svc = self._service
            self._service = self._discover_service()
            if self._service != old_svc:
                return self._call_subprocess(method, *args)
            raise

    def _call_subprocess(self, method: str, *args) -> str:
        """Fallback: call via dbus-send/qdbus/gdbus CLI."""
        service = self._service

        # Try dbus-send first (available on Windows via KDE Craft)
        dbus_send = _find_dbus_tool("dbus-send")
        if not dbus_send:
            dbus_send = "dbus-send"
        cmd_dbus_send = [
            dbus_send, "--session", "--print-reply",
            f"--dest={service}",
            DBUS_PATH,
            f"{DBUS_IFACE_SCRIPTING}.{method}",
        ]
        for a in args:
            if isinstance(a, bool):
                cmd_dbus_send.append(f"boolean:{str(a).lower()}")
            elif isinstance(a, int):
                cmd_dbus_send.append(f"int32:{a}")
            elif isinstance(a, float):
                cmd_dbus_send.append(f"double:{a}")
            elif isinstance(a, (list, tuple)):
                # dbus-send array syntax: array:<type>:v1,v2,v3
                if len(a) == 0:
                    cmd_dbus_send.append("array:string:")
                elif all(isinstance(item, int) and not isinstance(item, bool) for item in a):
                    items = ",".join(str(item) for item in a)
                    cmd_dbus_send.append(f"array:int32:{items}")
                else:
                    items = ",".join(str(item) for item in a)
                    cmd_dbus_send.append(f"array:string:{items}")
            else:
                cmd_dbus_send.append(f"string:{a}")
        try:
            result = subprocess.run(cmd_dbus_send, capture_output=True,
                                    text=True, encoding="utf-8",
                                    timeout=30, check=True)
            return self._parse_dbus_send_output(result.stdout.strip())
        except (FileNotFoundError, subprocess.CalledProcessError):
            pass

        # Try qdbus
        qdbus = _find_dbus_tool("qdbus") or "qdbus"
        cmd = [qdbus, service, DBUS_PATH,
               f"{DBUS_IFACE_SCRIPTING}.{method}"]
        for a in args:
            if isinstance(a, (list, tuple)):
                for item in a:
                    cmd.append(str(item))
            else:
                cmd.append(str(a))
        try:
            result = subprocess.run(cmd, capture_output=True, text=True,
                                    encoding="utf-8", timeout=30, check=True)
            return result.stdout.strip()
        except FileNotFoundError:
            pass

        # Try gdbus
        gdbus = _find_dbus_tool("gdbus") or "gdbus"
        cmd_gdbus = [
            gdbus, "call", "--session",
            "--dest", service,
            "--object-path", DBUS_PATH,
            "--method", f"{DBUS_IFACE_SCRIPTING}.{method}",
        ]
        for a in args:
            cmd_gdbus.append(str(a))
        result = subprocess.run(cmd_gdbus, capture_output=True, text=True,
                                encoding="utf-8", timeout=30, check=True)
        return result.stdout.strip()

    @staticmethod
    def _parse_dbus_send_output(output: str):
        """Parse dbus-send --print-reply output to extract the value.

        Returns:
            bool for a bare boolean reply
            str for other simple values
            list[str] for string arrays (as)
            list[dict] for variant arrays (av) containing dicts
            dict for dict entries (a{sv})
            "" for void returns
        """
        lines = output.strip().splitlines()
        payload = []
        for line in lines:
            if line.strip().startswith("method return "):
                continue
            payload.append(line)

        if not payload:
            return ""

        # A bare boolean reply must become a real bool: callers do bool(result)
        # and bool("false") would be True. Booleans nested in dicts/lists stay
        # strings ("true"/"false"), which existing callers compare against.
        if len(payload) == 1 and payload[0].strip().startswith("boolean "):
            return payload[0].strip()[8:].strip().lower() == "true"

        result, _ = KdenliveDBus._parse_dbus_value(payload, 0)
        return result

    @staticmethod
    def _parse_scalar(line: str):
        """Try to parse a scalar value from a stripped line. Returns (value, True) or (None, False)."""
        if line.startswith('string "'):
            return line[8:-1] if line.endswith('"') else line[7:], True
        for prefix, start in [("int32 ", 6), ("int64 ", 6), ("uint32 ", 7),
                               ("uint64 ", 7), ("double ", 7), ("boolean ", 8)]:
            if line.startswith(prefix):
                return line[start:], True
        return None, False

    @staticmethod
    def _parse_dbus_value(lines: list[str], idx: int):
        """Recursive parser for dbus-send --print-reply output.

        Returns (parsed_value, next_index).
        """
        while idx < len(lines):
            line = lines[idx].strip()
            if not line or line == ")":
                idx += 1
                continue

            # Multiline string: starts with 'string "' but no closing quote
            if line.startswith('string "') and not line.endswith('"'):
                parts = [line[8:]]  # content after 'string "'
                idx += 1
                while idx < len(lines):
                    raw = lines[idx]
                    idx += 1
                    stripped = raw.rstrip()
                    if stripped.endswith('"') and not stripped.endswith('\\"'):
                        parts.append(stripped[:-1])
                        return '\n'.join(parts), idx
                    parts.append(raw)
                return '\n'.join(parts), idx

            # Scalar
            val, ok = KdenliveDBus._parse_scalar(line)
            if ok:
                return val, idx + 1

            # Variant — unwrap; value may be inline or on next lines
            if line.startswith("variant"):
                rest = line[len("variant"):].strip()
                if rest:
                    # Inline scalar: "variant    int32 5"
                    scalar, ok = KdenliveDBus._parse_scalar(rest)
                    if ok:
                        return scalar, idx + 1
                    # Inline array start: "variant    array ["
                    if rest == "array [":
                        # Parse the array from subsequent lines
                        return KdenliveDBus._parse_array(lines, idx + 1)
                # Next line holds the value
                return KdenliveDBus._parse_dbus_value(lines, idx + 1)

            # Array
            if line == "array [":
                return KdenliveDBus._parse_array(lines, idx + 1)

            # Empty array
            if line == "array [" or line == "]":
                idx += 1
                continue

            # Dict entry
            if line == "dict entry(":
                idx += 1
                key, idx = KdenliveDBus._parse_dbus_value(lines, idx)
                val, idx = KdenliveDBus._parse_dbus_value(lines, idx)
                # Skip closing ")"
                if idx < len(lines) and lines[idx].strip() == ")":
                    idx += 1
                return (key, val), idx

            # Skip unknown lines
            idx += 1

        return "", idx

    @staticmethod
    def _parse_array(lines: list[str], idx: int):
        """Parse array contents starting after 'array ['. Returns (value, next_idx).

        Detects content type:
        - dict entry → returns dict
        - variant → returns list (of whatever the variants contain)
        - scalars → returns list[str]
        """
        items = []
        has_dict_entries = False

        while idx < len(lines):
            inner = lines[idx].strip()
            if inner == "]":
                idx += 1
                break
            if inner == "dict entry(":
                has_dict_entries = True
            val, idx = KdenliveDBus._parse_dbus_value(lines, idx)
            if val is not None and val != "":
                items.append(val)

        # If all items are (key, val) tuples → dict
        if has_dict_entries and items and all(isinstance(i, tuple) and len(i) == 2 for i in items):
            return dict(items), idx

        return items, idx

    # ── Project Management ─────────────────────────────────────────────

    def new_project(self, name: str = "", discard: bool = False) -> str:
        """Close the open project and start an untitled one, with no window; returns its file name ("untitled").

        With unsaved changes Kdenlive refuses (ProjectRefused "refused: unsaved changes") unless
        discard=True, which drops them without asking. `name` is not used by Kdenlive (save_project_as names it).
        """
        return str(self._project_call("scriptNewProjectEx", bool(discard)).get("name") or "untitled")

    def open_project(self, file_path: str, discard: bool = False) -> bool:
        """Open a .kdenlive file with no save question. Unsaved changes in the open project: ProjectRefused
        "refused: unsaved changes" unless discard=True. A missing file or an archive raises ProjectRefused too.
        A newer auto-saved version is never recovered and never asked about: the saved file opens, the autosave
        stays, and a Python warning says so. Returns True (opening the file that is already open and unchanged is a no-op)."""
        r = self._project_call("scriptOpenProjectEx", file_path, bool(discard))
        if r.get("warning"):
            # e.g. a newer auto-saved version exists: a script never gets the recovery question
            import warnings
            warnings.warn(str(r["warning"]), stacklevel=2)
        return True

    def _project_call(self, method: str, *args) -> dict:
        delay = 0.5
        for attempt in range(10):
            try:
                r = self._call(method, *args)
                break
            except (subprocess.CalledProcessError, OSError):
                # Kdenlive not answering yet (starting up): try again
                if attempt == 9:
                    raise
                time.sleep(delay)
                delay = min(delay * 1.5, 3.0)
        if not isinstance(r, dict):
            raise ProjectRefused(f"unexpected reply from {method}: {r!r}")
        if str(r.get("ok")).lower() != "true":
            raise ProjectRefused(str(r.get("error") or f"{method} failed"))
        return r

    def save_project(self) -> bool:
        """Save the open project to its file. False for an untitled project (use save_project_as):
        Kdenlive would open the "Save As" file dialog, which blocks every call."""
        return bool(self._call("scriptSaveProject"))

    def save_project_as(self, file_path: str) -> bool:
        return bool(self._call("scriptSaveProjectAs", file_path))

    def get_project_name(self) -> str:
        return self._call("scriptGetProjectName")

    def get_project_path(self) -> str:
        return self._call("scriptGetProjectPath")

    def get_project_fps(self) -> float:
        result = self._call("scriptGetProjectFps")
        return float(result) if isinstance(result, str) else result

    def get_project_resolution_width(self) -> int:
        result = self._call("scriptGetProjectResolutionWidth")
        return int(result) if isinstance(result, str) else result

    def get_project_resolution_height(self) -> int:
        result = self._call("scriptGetProjectResolutionHeight")
        return int(result) if isinstance(result, str) else result

    def get_project_property(self, key: str) -> str:
        return self._call("scriptGetProjectProperty", key)

    def set_project_property(self, key: str, value: str) -> bool:
        return bool(self._call("scriptSetProjectProperty", key, value))

    def get_project_duration(self) -> int:
        """Get total timeline duration in frames."""
        result = self._call("scriptGetProjectDuration")
        return int(result) if isinstance(result, str) else result

    def get_project_color_space(self) -> str:
        """Get project color space (e.g. '709' for Rec.709, '2020' for Rec.2020)."""
        result = self._call("scriptGetProjectColorSpace")
        return result if isinstance(result, str) else ""

    def set_project_color_space(self, color_space: str) -> bool:
        """Set project color space."""
        result = self._call("scriptSetProjectColorSpace", color_space)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_project_audio_sample_rate(self) -> int:
        """Get project audio sample rate in Hz."""
        result = self._call("scriptGetProjectAudioSampleRate")
        return int(result) if isinstance(result, str) else result

    # ── Undo / Redo ──────────────────────────────────────────────────

    def undo(self, steps: int = 1) -> bool:
        """Undo the last N operations. Returns True if at least one was undone."""
        result = self._call("scriptUndo", steps)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def redo(self, steps: int = 1) -> bool:
        """Redo the last N undone operations. Returns True if at least one was redone."""
        result = self._call("scriptRedo", steps)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def undo_status(self) -> dict:
        """Get undo/redo status: can_undo, can_redo, undo_text, redo_text, index, count."""
        result = self._call("scriptUndoStatus")
        if not isinstance(result, str) or not result:
            return {}
        d = {}
        for pair in result.split(";"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                d[k] = v
        return d

    def get_undo_state(self) -> dict:
        """{"index": int, "count": int, "clean": bool, "group_open": bool, "modified": bool} of the undo stack
        (scriptGetUndoIndex, scripting 4; "modified" = the project has unsaved changes, scripting 5). Cheap, and allowed inside a labelled batch, where an
        open group is not counted yet. Use it to check that nothing (a person in the UI, another
        script) moved the stack between two calls."""
        if self._use_batch():
            reply = self._batch_unguarded(_batch.encode_request([("scriptGetUndoIndex", ())]))
            v = dict(_batch.single_value(reply, "scriptGetUndoIndex"))
        else:
            v = dict(self._call("scriptGetUndoIndex"))
        return {"index": int(v.get("index", 0)), "count": int(v.get("count", 0)),
                "clean": str(v.get("clean")).lower() in ("true", "1"),
                "group_open": str(v.get("group_open")).lower() in ("true", "1"),
                "modified": str(v.get("modified")).lower() in ("true", "1")}

    # ── Shader effects from JSON (gen_*.json) ─────────────────────────

    def get_user_effects_dir(self) -> str:
        """Kdenlive's own effect folder of this user (AppData/kdenlive/effects on Windows); created if missing."""
        return str(self._call("scriptGetUserEffectsDir"))

    def reload_effects(self) -> list[str]:
        """Load the ae_*.json / gen_*.json shader effects again (new and changed files) and show them in
        the effect list, without a restart. Returns the effect ids loaded."""
        result = self._call("scriptReloadEffects")
        return [str(x) for x in result] if isinstance(result, list) else []

    def install_effect(self, name: str, descriptor: dict) -> str:
        """Write a shader effect descriptor (the ae_*.json format, e.g. ShaderEffect.descriptor from
        mcp_kdenlive.shaders.convert_shadertoy) as gen_<name>.json in the user's effect folder and load it.
        Returns the effect id (descriptor["effectId"]); raises if Kdenlive did not load it. The file stays,
        so a project using the effect opens again after a restart."""
        import json
        import re
        from pathlib import Path
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name or ""):
            raise ValueError(f"effect name {name!r}: use lower-case letters, digits and underscores")
        effect_id = str(descriptor.get("effectId") or "")
        if not effect_id or not descriptor.get("shader"):
            raise ValueError("descriptor needs effectId and shader")
        path = Path(self.get_user_effects_dir()) / f"gen_{name}.json"
        path.write_text(json.dumps(descriptor, indent=2) + "\n", encoding="utf-8", newline="\n")
        if effect_id not in self.reload_effects():
            raise RuntimeError(f"Kdenlive did not load {effect_id} from {path} (status must be 'implemented')")
        return effect_id

    # ── Media Pool (Bin) ───────────────────────────────────────────────

    def import_media(self, file_paths: list[str], folder_id: str = "-1") -> list[str]:
        """Import media files into the bin via scriptImportMedia.

        One call imports all paths and returns the bin ids in input order;
        files already in the bin are not imported twice. dbus-send splits
        string arrays on commas, so paths containing a comma go one per call
        (still a single-element array).
        """
        folder = folder_id or "-1"
        paths = [str(p) for p in file_paths]
        if not paths:
            return []
        groups = [paths] if not any("," in p for p in paths) else [[p] for p in paths]
        ids: list[str] = []
        for group in groups:
            res = self._call("scriptImportMedia", group, folder)
            if isinstance(res, str):
                ids.extend(r for r in res.split("\n") if r)
            elif res:
                ids.extend(str(r) for r in res)
        return ids

    def create_folder(self, name: str, parent_id: str = "-1") -> str:
        return self._call("scriptCreateFolder", name, parent_id)

    def get_all_clip_ids(self) -> list[str]:
        result = self._call("scriptGetAllClipIds")
        if isinstance(result, str):
            return [r for r in result.split("\n") if r] if result else []
        return list(result) if result else []

    def get_folder_clip_ids(self, folder_id: str) -> list[str]:
        result = self._call("scriptGetFolderClipIds", folder_id)
        if isinstance(result, str):
            return [r for r in result.split("\n") if r] if result else []
        return list(result) if result else []

    def get_clip_properties(self, bin_id: str) -> dict:
        """Get clip properties from the bin (name, duration, type, url)."""
        try:
            result = self._call("scriptGetClipProperties", bin_id)
            if isinstance(result, dict):
                return result
            if isinstance(result, list):
                d = {}
                for item in result:
                    if isinstance(item, tuple) and len(item) == 2:
                        d[item[0]] = item[1]
                    elif isinstance(item, dict):
                        d.update(item)
                return d if d else {"id": bin_id}
            return {"id": bin_id}
        except Exception:
            return {"id": bin_id}

    def rename_bin_clip(self, bin_id: str, new_name: str) -> bool:
        """Rename a clip in the bin."""
        result = self._call("scriptRenameBinClip", bin_id, new_name)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def move_bin_clip(self, bin_id: str, target_folder_id: str) -> bool:
        """Move a bin clip to a different folder."""
        result = self._call("scriptMoveBinClip", bin_id, target_folder_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_clip_metadata(self, bin_id: str) -> dict:
        """Get extended metadata for a bin clip (codec, resolution, file size, etc.)."""
        result = self._call("scriptGetClipMetadata", bin_id)
        return self._result_to_dict(result)

    def delete_bin_clip(self, bin_id: str) -> bool:
        return bool(self._call("scriptDeleteBinClip", bin_id))

    def relink_bin_clip(self, bin_id: str, new_file_path: str) -> bool:
        """Relink a bin clip to a new file. Preserves all timeline instances."""
        result = self._call("scriptRelinkBinClip", bin_id, new_file_path)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def create_title_clip(self, title_xml: str, duration_frames: int,
                          clip_name: str = "Title clip",
                          folder_id: str = "-1") -> str:
        """Create a title clip in the bin. Returns bin ID or '-1'.

        If *title_xml* contains newlines, it is base64-encoded with a
        ``base64:`` prefix to survive dbus-send on Windows.  The C++
        ``scriptCreateTitleClip`` detects the prefix and decodes.
        """
        xml_to_send = title_xml
        if "\n" in title_xml:
            import base64
            xml_to_send = "base64:" + base64.b64encode(
                title_xml.encode("utf-8")).decode("ascii")
        result = self._call("scriptCreateTitleClip",
                            xml_to_send, duration_frames, clip_name, folder_id)
        return str(result) if result else "-1"

    def get_title_xml(self, bin_id: str) -> str:
        """Get the XML content of a title clip. Returns empty string if not found."""
        result = self._call("scriptGetTitleXml", bin_id)
        return str(result) if result else ""

    def set_title_xml(self, bin_id: str, new_xml: str) -> bool:
        """Set the XML content of a title clip and reload. Returns True on success.

        If *new_xml* contains newlines, it is base64-encoded with a
        ``base64:`` prefix.  The C++ side detects and decodes.
        """
        xml_to_send = new_xml
        if "\n" in new_xml:
            import base64
            xml_to_send = "base64:" + base64.b64encode(
                new_xml.encode("utf-8")).decode("ascii")
        result = self._call("scriptSetTitleXml", bin_id, xml_to_send)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Timeline ───────────────────────────────────────────────────────

    def get_track_count(self, track_type: str) -> int:
        result = self._call("scriptGetTrackCount", track_type)
        return int(result) if isinstance(result, str) else result

    def get_track_info(self, track_index: int) -> dict:
        result = self._call("scriptGetTrackInfo", track_index)
        return dict(result) if result and not isinstance(result, str) else {}

    def get_all_tracks_info(self) -> list[dict]:
        result = self._call("scriptGetAllTracksInfo")
        if isinstance(result, list):
            out = []
            for t in result:
                if isinstance(t, dict):
                    out.append(t)
                elif isinstance(t, list):
                    # list of (key, val) tuples
                    d = {}
                    for item in t:
                        if isinstance(item, tuple) and len(item) == 2:
                            d[item[0]] = item[1]
                    if d:
                        out.append(d)
            return out
        return []

    def add_track(self, name: str, audio_track: bool) -> int:
        result = self._call("scriptAddTrack", name, audio_track)
        return int(result) if isinstance(result, str) else result

    def delete_track(self, track_id: int) -> bool:
        result = self._call("scriptDeleteTrack", track_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def insert_space(self, track_id: int, position: int, duration: int,
                     all_tracks: bool = False) -> bool:
        """Insert blank space at position, pushing clips right."""
        result = self._call("scriptInsertSpace", track_id, position, duration, all_tracks)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def remove_space(self, track_id: int, position: int,
                     all_tracks: bool = False) -> bool:
        """Remove blank space at position, pulling clips left."""
        result = self._call("scriptRemoveSpace", track_id, position, all_tracks)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def insert_clip(self, bin_clip_id: str, track_id: int, position: int,
                    in_point: int | None = None, out_point: int | None = None) -> int:
        """Insert a bin clip; returns the timeline clip id or -1.

        bin_clip_id may carry the prefix "A" (sound only) or "V" (picture only). With in_point
        and out_point (source frames, out inclusive: duration = out - in + 1) the clip is
        inserted with that source window in one step and one undo entry ("id/in/out", as the
        clip monitor's zone is inserted). Prefer this to insert + slip_clip: live 2026-12-07, a slipped clip
        falls back to in 0 when Kdenlive reinserts it (mix, move on the same track, speed),
        a clip inserted with its zone keeps its in point.
        """
        track_id = self._known_track(track_id)
        if track_id is None:
            return -1  # Non-existent track
        if in_point is not None or out_point is not None:
            if "/" in str(bin_clip_id):
                raise ValueError(f"bin_clip_id {bin_clip_id!r} already holds a zone")
            if in_point is None or out_point is None:
                raise ValueError("give both in_point and out_point (out inclusive)")
            start, end = int(in_point), int(out_point)
            if start < 0 or end < start:
                raise ValueError(f"bad zone in={in_point} out={out_point}")
            bin_clip_id = f"{bin_clip_id}/{start}/{end}"
        result = self._call("scriptInsertClip", bin_clip_id, track_id, position)
        return int(result) if isinstance(result, str) else result

    def insert_clips_sequentially(self, bin_clip_ids: list[str], track_id: int,
                                   start_position: int) -> list[int]:
        tid = self._known_track(track_id)
        if tid is None:
            raise ValueError(f"Invalid track_id {track_id}. Valid: {sorted(self._get_valid_track_ids())}")
        track_id = tid
        result = self._call("scriptInsertClipsSequentially",
                            bin_clip_ids, track_id, start_position)
        if isinstance(result, list):
            return [int(x) for x in result if x is not None]
        if isinstance(result, str) and result:
            return [int(x) for x in result.split("\n") if x]
        return []

    def move_clip(self, clip_id: int, track_id: int, position: int) -> bool:
        track_id = self._known_track(track_id)
        if track_id is None:
            return False  # Non-existent track
        return bool(self._call("scriptMoveClip", clip_id, track_id, position))

    def resize_clip(self, clip_id: int, new_duration: int, from_right: bool) -> int:
        result = self._call("scriptResizeClip", clip_id, new_duration, from_right)
        return int(result) if isinstance(result, str) else result

    def delete_timeline_clip(self, clip_id: int) -> bool:
        return bool(self._call("scriptDeleteTimelineClip", clip_id))

    def _known_track(self, track_id) -> int | None:
        """The track id as an int when the project has that track, else None. Takes the id as D-Bus gives
        it ("3") or as an int; a lookup of "3" in the set of ints found nothing, and the calls failed
        without an error (get_clips_on_track gave [])."""
        try:
            tid = int(track_id)
        except (TypeError, ValueError):
            return None
        valid = self._get_valid_track_ids()
        return tid if not valid or tid in valid else None

    def _get_valid_track_ids(self) -> set[int]:
        """Return set of valid track IDs from current project."""
        tracks = self.get_all_tracks_info()
        ids = set()
        for t in tracks:
            tid = t.get("id")
            if tid is not None:
                ids.add(int(tid))
        return ids

    def get_clips_on_track(self, track_id: int) -> list[dict]:
        """Get all clips on a track. Validates track_id to prevent crash."""
        track_id = self._known_track(track_id)
        if track_id is None:
            return []  # Non-existent track — would crash Kdenlive
        result = self._call("scriptGetClipsOnTrack", track_id)
        if isinstance(result, list):
            out = []
            for c in result:
                if isinstance(c, dict):
                    out.append(c)
                elif isinstance(c, list):
                    d = {}
                    for item in c:
                        if isinstance(item, tuple) and len(item) == 2:
                            d[item[0]] = item[1]
                    if d:
                        out.append(d)
            return out
        return []

    def get_timeline_clip_info(self, clip_id: int) -> dict:
        result = self._call("scriptGetTimelineClipInfo", clip_id)
        return self._result_to_dict(result)

    def cut_clip(self, clip_id: int, position: int) -> bool:
        return bool(self._call("scriptCutClip", clip_id, position))

    def slip_clip(self, clip_id: int, offset: int) -> bool:
        """Slip a clip's source in/out points by offset frames.

        Positive offset moves the source window forward (later in source).
        Negative offset moves it backward (earlier in source).
        Timeline position and duration remain unchanged.

        Args:
            clip_id: Timeline clip ID.
            offset: Number of frames to slip.
        """
        result = self._call("scriptSlipClip", clip_id, offset)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Ripple/Roll/Slide Editing ────────────────────────────────────

    def ripple_delete(self, clip_id: int) -> bool:
        """Delete a clip and close the gap (ripple delete)."""
        result = self._call("scriptRippleDelete", clip_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def ripple_trim(self, clip_id: int, delta: int, from_right: bool = True) -> bool:
        """Trim a clip and shift following clips. Positive delta = extend, negative = shrink."""
        result = self._call("scriptRippleTrim", clip_id, delta, from_right)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def roll_edit(self, clip_id: int, delta: int) -> bool:
        """Roll edit: move cut point between two adjacent clips."""
        result = self._call("scriptRollEdit", clip_id, delta)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def slide_edit(self, clip_id: int, delta: int) -> bool:
        """Slide edit: move clip while adjusting neighbors to fill gaps."""
        result = self._call("scriptSlideEdit", clip_id, delta)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Transitions & Mixes ────────────────────────────────────────────

    def add_mix(self, clip_id_a: int, clip_id_b: int, duration_frames: int) -> bool:
        return bool(self._call("scriptAddMix", clip_id_a, clip_id_b, duration_frames))

    def add_mix_of_type(self, clip_id_a: int, clip_id_b: int, duration_frames: int,
                        transition_id: str = "luma") -> bool:
        """Mix of a given type (id from get_available_transitions). The clips need free
        frames after A and before B, as in the UI."""
        return bool(self._call("scriptAddMixOfType", clip_id_a, clip_id_b,
                               duration_frames, transition_id))

    def set_mix_param(self, clip_id: int, name: str, value: str) -> bool:
        """Set a parameter of the mix that ends at clip_id (undoable, like the mix panel)."""
        return bool(self._call("scriptSetMixParam", clip_id, name, str(value)))

    def add_composition(self, transition_id: str, track_id: int,
                        position: int, duration: int) -> int:
        result = self._call("scriptAddComposition",
                            transition_id, track_id, position, duration)
        return int(result) if isinstance(result, str) else result

    def remove_mix(self, clip_id: int) -> bool:
        return bool(self._call("scriptRemoveMix", clip_id))

    def get_available_transitions(self) -> list[dict]:
        """Get all available transition/mix types with id and name."""
        result = self._call("scriptGetAvailableTransitions")
        if isinstance(result, list):
            out = []
            for item in result:
                if isinstance(item, dict):
                    out.append(item)
                elif isinstance(item, list):
                    d = {}
                    for pair in item:
                        if isinstance(pair, tuple) and len(pair) == 2:
                            d[pair[0]] = pair[1]
                    if d:
                        out.append(d)
            return out
        return []

    def get_mix_params(self, clip_id: int) -> dict:
        """Get parameters of a mix/transition on a clip."""
        result = self._call("scriptGetMixParams", clip_id)
        return self._result_to_dict(result)

    def set_mix_duration(self, clip_id: int, new_duration: int) -> bool:
        """Change the duration of the mix that starts ``clip_id`` (centred on the cut). False, and nothing
        changed, when there is no mix or the clips have too few spare frames for that duration; True when
        the mix has that duration now (one undo step)."""
        result = self._call("scriptSetMixDuration", clip_id, new_duration)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Compositions ──────────────────────────────────────────────────

    def get_compositions(self) -> list[dict]:
        result = self._call("scriptGetCompositions")
        if isinstance(result, list):
            return [dict(c) for c in result] if result else []
        return []

    def get_composition_info(self, compo_id: int) -> dict:
        result = self._call("scriptGetCompositionInfo", compo_id)
        return self._result_to_dict(result)

    def move_composition(self, compo_id: int, track_id: int, position: int) -> bool:
        return bool(self._call("scriptMoveComposition", compo_id, track_id, position))

    def resize_composition(self, compo_id: int, new_duration: int, from_right: bool = True) -> int:
        result = self._call("scriptResizeComposition", compo_id, new_duration, from_right)
        return int(result) if isinstance(result, str) else result

    def delete_composition(self, compo_id: int) -> bool:
        return bool(self._call("scriptDeleteComposition", compo_id))

    def get_composition_types(self) -> list[dict]:
        result = self._call("scriptGetCompositionTypes")
        if isinstance(result, list):
            return [dict(t) for t in result] if result else []
        return []

    def set_composition_param(self, compo_id: int, param_name: str,
                              value: str) -> bool:
        """Set a single parameter on a composition."""
        return bool(self._call("scriptSetCompositionParam", compo_id,
                               param_name, value))

    def get_composition_param(self, compo_id: int, param_name: str) -> str:
        """Read a single parameter value from a composition."""
        result = self._call("scriptGetCompositionParam", compo_id, param_name)
        return result if isinstance(result, str) else ""

    # ── Effects ────────────────────────────────────────────────────────

    def get_available_effects(self) -> list[dict]:
        """Get all available effects with id, name, and type (audio/video)."""
        result = self._call("scriptGetAvailableEffects")
        if isinstance(result, list):
            out = []
            for item in result:
                if isinstance(item, dict):
                    out.append(item)
                elif isinstance(item, list):
                    d = {}
                    for pair in item:
                        if isinstance(pair, tuple) and len(pair) == 2:
                            d[pair[0]] = pair[1]
                    if d:
                        out.append(d)
            return out
        return []

    def add_clip_effect(self, clip_id: int, effect_id: str,
                        params: dict[str, str] | None = None) -> bool:
        """Add an effect to a timeline clip with optional parameters.

        When any parameter value contains a comma, falls back to adding
        the effect without params first, then setting each param
        individually via scriptSetEffectParam.  This avoids the dbus-send
        array:string: comma-splitting bug.
        """
        if params and any("," in str(v) for v in params.values()):
            ok = bool(self._call("scriptAddClipEffect", clip_id, effect_id,
                                 [], []))
            if not ok:
                return False
            for k, v in params.items():
                self._call("scriptSetEffectParam", clip_id, effect_id,
                           k, str(v))
            return True
        keys = list(params.keys()) if params else []
        values = list(params.values()) if params else []
        return bool(self._call("scriptAddClipEffect", clip_id, effect_id,
                               keys, values))

    def remove_clip_effect(self, clip_id: int, effect_id: str) -> bool:
        """Remove an effect from a timeline clip by effect ID."""
        return bool(self._call("scriptRemoveClipEffect", clip_id, effect_id))

    def get_clip_effects(self, clip_id: int) -> str:
        """Get comma-separated list of effect names on a timeline clip."""
        result = self._call("scriptGetClipEffects", clip_id)
        return result if isinstance(result, str) else ""

    def get_clip_effect_ids(self, clip_id: int) -> list:
        """Asset ids of the effects on a timeline clip (e.g. ["qtblend"]); names are translated, ids are not."""
        result = self._call("scriptGetClipEffectIds", clip_id)
        return [str(x) for x in result] if isinstance(result, list) else []

    def get_clip_note(self, clip_id: int) -> str:
        """Free text note stored on a timeline clip (saved with the project). Empty when none."""
        result = self._call("scriptGetClipNote", clip_id)
        return result if isinstance(result, str) else ""

    def set_clip_note(self, clip_id: int, text: str) -> bool:
        return bool(self._call("scriptSetClipNote", clip_id, text))

    def begin_undo_group(self, label: str) -> bool:
        """Every undoable change until end_undo_group() becomes one undo step. Groups nest."""
        return bool(self._call("scriptBeginUndoGroup", label))

    def end_undo_group(self) -> bool:
        return bool(self._call("scriptEndUndoGroup"))

    def set_effect_param(self, clip_id: int, effect_id: str,
                         param_name: str, value: str) -> bool:
        """Set a single parameter on an existing effect.

        If *param_name* is ``shader_text``, the value is base64-encoded
        before sending over D-Bus to avoid truncation of multi-line
        shader code.  The MLT ``placebo.shader`` filter detects the
        ``base64:`` prefix and decodes automatically.
        """
        if param_name == "shader_text" and value and "\n" in value:
            import base64
            value = "base64:" + base64.b64encode(
                value.encode("utf-8")).decode("ascii")
        return bool(self._call("scriptSetEffectParam", clip_id, effect_id,
                               param_name, value))

    def get_effect_param(self, clip_id: int, effect_id: str,
                         param_name: str) -> str:
        """Read a single parameter value from an effect."""
        result = self._call("scriptGetEffectParam", clip_id, effect_id,
                            param_name)
        return result if isinstance(result, str) else ""

    def set_effect_expression(self, clip_id: int, effect_id: str,
                              param_name: str, expression: str,
                              base_value: float) -> bool:
        """Attach a JavaScript expression to an effect parameter."""
        return bool(self._call("scriptSetEffectExpression", clip_id,
                               effect_id, param_name, expression, base_value))

    def clear_effect_expression(self, clip_id: int, effect_id: str,
                                param_name: str) -> bool:
        """Remove a JavaScript expression from an effect parameter."""
        return bool(self._call("scriptClearEffectExpression", clip_id,
                               effect_id, param_name))

    # ── Effect Keyframes ──────────────────────────────────────────────

    def copy_clip_effects(self, clip_id: int) -> str:
        """Copy all effects from a clip as XML string."""
        result = self._call("scriptCopyClipEffects", clip_id)
        return result if isinstance(result, str) else ""

    def paste_clip_effects(self, target_clip_id: int, effects_xml: str) -> bool:
        """Paste effects XML onto a target clip."""
        result = self._call("scriptPasteClipEffects", target_clip_id, effects_xml)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_effect_keyframes(self, clip_id: int,
                             effect_index: int) -> list[dict]:
        """Get all keyframes for an effect on a timeline clip.

        Args:
            clip_id: Timeline clip ID.
            effect_index: 0-based index of the effect in the clip's effect stack.

        Returns list of dicts with keys: frame, type, value.
        """
        result = self._call("scriptGetEffectKeyframes", clip_id, effect_index)
        if isinstance(result, list):
            out = []
            for item in result:
                if isinstance(item, dict):
                    out.append(item)
                elif isinstance(item, list):
                    d = {}
                    for pair in item:
                        if isinstance(pair, tuple) and len(pair) == 2:
                            d[pair[0]] = pair[1]
                    if d:
                        out.append(d)
            return out
        return []

    def add_effect_keyframe(self, clip_id: int, effect_index: int,
                            frame: int, value: float = 0.0,
                            keyframe_type: int = -1) -> bool:
        """Add a keyframe to an effect.

        Args:
            clip_id: Timeline clip ID.
            effect_index: 0-based effect index in the stack.
            frame: Frame position (relative to clip start).
            value: Normalized value 0.0–1.0.
            keyframe_type: KeyframeType enum (-1 = use value-based add,
                0=linear, 1=discrete, 2=smooth, 3=smooth_natural, ...).
        """
        result = self._call("scriptAddEffectKeyframe", clip_id, effect_index,
                            frame, value, keyframe_type)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def remove_effect_keyframe(self, clip_id: int, effect_index: int,
                               frame: int) -> bool:
        """Remove a keyframe from an effect.

        Args:
            clip_id: Timeline clip ID.
            effect_index: 0-based effect index in the stack.
            frame: Frame position of the keyframe to remove.
        """
        result = self._call("scriptRemoveEffectKeyframe", clip_id,
                            effect_index, frame)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def update_effect_keyframe(self, clip_id: int, effect_index: int,
                               old_frame: int, new_frame: int,
                               value: float = -1.0) -> bool:
        """Move and/or update a keyframe value.

        Args:
            clip_id: Timeline clip ID.
            effect_index: 0-based effect index in the stack.
            old_frame: Current frame position of the keyframe.
            new_frame: New frame position (same as old_frame to only change value).
            value: New normalized value 0.0–1.0 (-1 to keep existing value).
        """
        result = self._call("scriptUpdateEffectKeyframe", clip_id,
                            effect_index, old_frame, new_frame, value)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Effect Keyframes by parameter name ──────────────────────────

    def get_effect_keyframes_by_param(self, clip_id: int, effect_id: str,
                                       param_name: str = "") -> list[dict]:
        """Get keyframes for a specific effect parameter by name.

        Args:
            clip_id: Timeline clip ID.
            effect_id: Effect asset ID (e.g. "volume", "qtblend").
            param_name: Parameter name (e.g. "opacity"). Empty for primary param.
        """
        result = self._call("scriptGetEffectKeyframesByParam",
                            clip_id, effect_id, param_name)
        if isinstance(result, list):
            return [item if isinstance(item, dict) else {} for item in result]
        return []

    def add_effect_keyframe_by_param(self, clip_id: int, effect_id: str,
                                      param_name: str, frame: int,
                                      value: str = "", keyframe_type: int = -1) -> bool:
        """Add keyframe to a specific parameter by name.

        Args:
            clip_id: Timeline clip ID.
            effect_id: Effect asset ID.
            param_name: Parameter name.
            frame: Frame position.
            value: Value as string (effect-specific format).
            keyframe_type: 0=discrete, 1=linear, 2=smooth, -1=default(linear).
        """
        result = self._call("scriptAddEffectKeyframeByParam",
                            clip_id, effect_id, param_name,
                            frame, value, keyframe_type)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def remove_effect_keyframe_by_param(self, clip_id: int, effect_id: str,
                                         param_name: str, frame: int) -> bool:
        """Remove keyframe from a specific parameter by name.

        Args:
            clip_id: Timeline clip ID.
            effect_id: Effect asset ID.
            param_name: Parameter name.
            frame: Frame position.
        """
        result = self._call("scriptRemoveEffectKeyframeByParam",
                            clip_id, effect_id, param_name, frame)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Speed ─────────────────────────────────────────────────────────

    def set_clip_speed(self, clip_id: int, speed: float,
                       pitch_compensate: bool = False) -> bool:
        """Set clip speed. speed is percentage: 100=normal, 50=half, 200=double."""
        return bool(self._call("scriptSetClipSpeed", clip_id, speed, pitch_compensate))

    # ── Clip Transform Keyframes ─────────────────────────────────────

    def get_clip_transform_keyframes(self, clip_id: int) -> list[dict]:
        """Get transform keyframes (position, size, opacity) from qtblend effect."""
        result = self._call("scriptGetClipTransformKeyframes", clip_id)
        if isinstance(result, list):
            out = []
            for item in result:
                if isinstance(item, dict):
                    out.append(item)
                elif isinstance(item, list):
                    d = {}
                    for pair in item:
                        if isinstance(pair, tuple) and len(pair) == 2:
                            d[pair[0]] = pair[1]
                    if d:
                        out.append(d)
            return out
        return []

    def set_clip_transform(self, clip_id: int, frame: int,
                           x: int, y: int, width: int, height: int,
                           opacity: float = 1.0) -> bool:
        """Set a transform keyframe on a clip (position + size + opacity) at ``frame``, with one undo step.
        Adds the clip's transform effect when it has none. ``opacity`` is 0 to 1 (clamped). Every animated
        parameter of the effect (rect, rotation, rotation anchor) gets a key at that frame, so a later trim
        moves them together."""
        result = self._call("scriptSetClipTransform", clip_id,
                            frame, x, y, width, height, opacity)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def remove_clip_transform_keyframe(self, clip_id: int, frame: int) -> bool:
        """Remove a transform keyframe from a clip."""
        result = self._call("scriptRemoveClipTransformKeyframe", clip_id, frame)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Clip Properties ──────────────────────────────────────────────

    def get_clip_opacity(self, clip_id: int) -> float:
        """Get clip opacity (0.0-1.0). Returns -1 on error."""
        result = self._call("scriptGetClipOpacity", clip_id)
        return float(result) if isinstance(result, str) else result

    def set_clip_opacity(self, clip_id: int, opacity: float) -> bool:
        """Set clip opacity (0.0-1.0). Adds qtblend effect if needed."""
        result = self._call("scriptSetClipOpacity", clip_id, opacity)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def is_clip_enabled(self, clip_id: int) -> bool:
        """Check if a clip is enabled (not disabled/blind)."""
        result = self._call("scriptIsClipEnabled", clip_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def set_clip_enabled(self, clip_id: int, enabled: bool) -> bool:
        """Enable or disable a clip (blind eye toggle)."""
        result = self._call("scriptSetClipEnabled", clip_id, enabled)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_clip_color(self, clip_id: int) -> str:
        """Get clip color tags (semicolon-separated hex colors, e.g. '#ff0000;#00ff00'). Returns empty string if not found."""
        result = self._call("scriptGetClipColor", clip_id)
        return str(result) if result else ""

    def set_clip_color(self, clip_id: int, color_tag: str) -> bool:
        """Set clip color tags (semicolon-separated hex colors, e.g. '#ff0000;#00ff00')."""
        result = self._call("scriptSetClipColor", clip_id, color_tag)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Time Remap (speed ramping) ───────────────────────────────────

    def enable_time_remap(self, clip_id: int, enable: bool = True) -> bool:
        """Enable or disable time remap (variable speed) on a clip."""
        result = self._call("scriptEnableTimeRemap", clip_id, enable)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_time_remap(self, clip_id: int) -> dict:
        """Get time remap info for a clip.

        Returns dict with keys: enabled, time_map, pitch, image_mode.
        time_map format: "timecode=seconds;timecode=seconds;..."
        """
        result = self._call("scriptGetTimeRemap", clip_id)
        if isinstance(result, dict):
            return result
        return {}

    def set_time_remap(self, clip_id: int, time_map: str = "",
                       pitch: int = 0, image_mode: str = "nearest") -> bool:
        """Set time remap keyframes on a clip (must be enabled first).

        Args:
            clip_id: Timeline clip ID.
            time_map: Keyframe data "timecode=seconds;timecode=seconds;..."
            pitch: 1 for pitch compensation, 0 for normal.
            image_mode: "nearest" (sharp) or "blend" (interpolated).
        """
        result = self._call("scriptSetTimeRemap", clip_id, time_map, pitch, image_mode)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Audio ─────────────────────────────────────────────────────────

    def split_audio(self, clip_id: int) -> bool:
        """Separate audio from a video clip onto its own track."""
        result = self._call("scriptSplitAudio", clip_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def set_clip_volume(self, clip_id: int, dB: float) -> bool:
        """Set audio volume (gain) on a timeline clip in dB."""
        return bool(self._call("scriptSetClipVolume", clip_id, dB))

    def get_clip_volume(self, clip_id: int) -> float:
        """Get the current audio volume of a timeline clip in dB."""
        result = self._call("scriptGetClipVolume", clip_id)
        return float(result) if isinstance(result, str) else result

    def set_audio_fade(self, clip_id: int, fade_in_frames: int, fade_out_frames: int) -> bool:
        """Set audio fade in/out. Pass -1 to skip a fade."""
        return bool(self._call("scriptSetAudioFade", clip_id, fade_in_frames, fade_out_frames))

    def set_clip_pan(self, clip_id: int, pan: float) -> bool:
        """Set audio pan. -100 = full left, 0 = center, +100 = full right."""
        result = self._call("scriptSetClipPan", clip_id, pan)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_clip_pan(self, clip_id: int) -> float:
        """Get audio pan (-100 to +100). 0 = center."""
        result = self._call("scriptGetClipPan", clip_id)
        return float(result) if isinstance(result, str) else result

    def set_track_mute(self, track_id: int, mute: bool) -> bool:
        """Mute or unmute a track."""
        return bool(self._call("scriptSetTrackMute", track_id, mute))

    def get_track_mute(self, track_id: int) -> bool:
        """Check if a track is muted."""
        result = self._call("scriptGetTrackMute", track_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def set_track_locked(self, track_id: int, locked: bool) -> bool:
        """Lock or unlock a track."""
        return bool(self._call("scriptSetTrackLocked", track_id, locked))

    def get_track_locked(self, track_id: int) -> bool:
        """Check if a track is locked."""
        result = self._call("scriptGetTrackLocked", track_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def set_track_hidden(self, track_id: int, hidden: bool) -> bool:
        """Hide or show a track."""
        return bool(self._call("scriptSetTrackHidden", track_id, hidden))

    def get_track_hidden(self, track_id: int) -> bool:
        """Check if a track is hidden."""
        result = self._call("scriptGetTrackHidden", track_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_track_name(self, track_id: int) -> str:
        """Get track name/label."""
        result = self._call("scriptGetTrackName", track_id)
        return result if isinstance(result, str) else ""

    def set_track_name(self, track_id: int, name: str) -> bool:
        """Set track name/label."""
        result = self._call("scriptSetTrackName", track_id, name)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_track_color(self, track_id: int) -> int:
        """Get track color index. Returns -1 if not set."""
        result = self._call("scriptGetTrackColor", track_id)
        return int(result) if isinstance(result, str) and result else -1

    def set_track_color(self, track_id: int, color: int) -> bool:
        """Set track color index."""
        result = self._call("scriptSetTrackColor", track_id, color)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_track_solo(self, track_id: int) -> bool:
        """Check if track is solo'd."""
        result = self._call("scriptGetTrackSolo", track_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def set_track_solo(self, track_id: int, solo: bool) -> bool:
        """Solo or unsolo a track."""
        result = self._call("scriptSetTrackSolo", track_id, solo)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_audio_levels(self, bin_id: str, stream: int = 0, downsample: int = 1,
                         mode: int = 0) -> list[float]:
        """Get normalized audio levels (0.0-1.0) from a media pool clip.

        mode: 0=peak (default), 1=RMS.
        """
        result = self._call("scriptGetAudioLevels", bin_id, stream, downsample, mode)
        if isinstance(result, list):
            try:
                return [float(v) for v in result]
            except (ValueError, TypeError):
                return []
        return []

    # ── Markers & Guides ───────────────────────────────────────────────

    def add_guide(self, frame: int, comment: str, category: int) -> bool:
        return bool(self._call("scriptAddGuide", frame, comment, category))

    def create_color_clip(self, name: str, color: str, duration: int, folder_id: str = "-1") -> str:
        """Create a color clip in the bin (one undo step). color: "#RRGGBB", "#RRGGBBAA",
        "0xRRGGBBAA" or a color name; duration in frames; folder_id "-1" = root.
        Returns the bin id, or "-1" for a bad color, duration or folder."""
        return str(self._call("scriptCreateColorClip", name, color, int(duration), str(folder_id)))

    def get_version(self) -> dict:
        """{"kdenlive": "26.12.0", "mlt": "7.42.0", "qt": "6.12.0", "scripting": 2}; "scripting" is
        the revision of the scripting API (2: scriptBatch, scriptCreateColorClip, scriptGetVersion).
        A build without scriptGetVersion gives {"scripting": 1} and the error text under "error"."""
        try:
            if self._use_batch():
                reply = self._batch_unguarded(_batch.encode_request([("scriptGetVersion", ())]))
                return dict(_batch.single_value(reply, "scriptGetVersion"))
            return dict(self._call("scriptGetVersion"))
        except Exception as exc:  # noqa: BLE001 - an older build has no such method
            return {"scripting": 1, "error": str(exc)}

    def get_guides(self) -> list[dict]:
        result = self._call("scriptGetGuides")
        if isinstance(result, str):
            return []
        return [dict(g) for g in result] if result else []

    def delete_guide(self, frame: int) -> bool:
        return bool(self._call("scriptDeleteGuide", frame))

    def delete_guides_by_category(self, category: int) -> bool:
        return bool(self._call("scriptDeleteGuidesByCategory", category))

    # ── Clip Markers ──────────────────────────────────────────────────

    def add_clip_marker(self, bin_id: str, frame: int, comment: str, category: int) -> bool:
        return bool(self._call("scriptAddClipMarker", bin_id, frame, comment, category))

    def get_clip_markers(self, bin_id: str) -> list[dict]:
        result = self._call("scriptGetClipMarkers", bin_id)
        if isinstance(result, str):
            return []
        if isinstance(result, list):
            out = []
            for m in result:
                if isinstance(m, dict):
                    out.append(m)
                elif isinstance(m, list):
                    d = {}
                    for item in m:
                        if isinstance(item, tuple) and len(item) == 2:
                            d[item[0]] = item[1]
                    if d:
                        out.append(d)
            return out
        return []

    def delete_clip_marker(self, bin_id: str, frame: int) -> bool:
        return bool(self._call("scriptDeleteClipMarker", bin_id, frame))

    def delete_clip_markers_by_category(self, bin_id: str, category: int) -> bool:
        return bool(self._call("scriptDeleteClipMarkersByCategory", bin_id, category))

    # ── Playback & Monitor ─────────────────────────────────────────────

    def seek(self, frame: int) -> None:
        self._call("scriptSeek", frame)

    def get_position(self) -> int:
        result = self._call("scriptGetPosition")
        return int(result) if isinstance(result, str) else result

    def play(self) -> None:
        self._call("scriptPlay")

    def pause(self) -> None:
        self._call("scriptPause")

    def set_playback_speed(self, speed: float) -> bool:
        """Set preview playback speed. Positive=forward, negative=rewind."""
        result = self._call("scriptSetPlaybackSpeed", speed)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_playback_speed(self) -> float:
        """Get current preview playback speed."""
        result = self._call("scriptGetPlaybackSpeed")
        return float(result) if result else 0.0

    # ── Timeline Navigation ──────────────────────────────────────────

    def go_to_next_marker(self) -> int:
        """Seek to the next guide/marker. Returns frame or -1."""
        result = self._call("scriptGoToNextMarker")
        return int(result) if isinstance(result, str) else result

    def go_to_previous_marker(self) -> int:
        """Seek to the previous guide/marker. Returns frame or -1."""
        result = self._call("scriptGoToPreviousMarker")
        return int(result) if isinstance(result, str) else result

    def go_to_next_edit(self) -> int:
        """Seek to the next clip boundary. Returns frame or -1."""
        result = self._call("scriptGoToNextEdit")
        return int(result) if isinstance(result, str) else result

    def go_to_previous_edit(self) -> int:
        """Seek to the previous clip boundary. Returns frame or -1."""
        result = self._call("scriptGoToPreviousEdit")
        return int(result) if isinstance(result, str) else result

    # ── Scene Detection ───────────────────────────────────────────────

    def detect_scenes(self, bin_clip_id: str, threshold: float = 0.4,
                      min_duration: int = 0) -> list[float]:
        """Detect scene cuts in a clip using FFmpeg scene detection.

        Args:
            bin_clip_id: Clip ID in the bin/media pool.
            threshold: Sensitivity 0.0-1.0 (lower = more cuts). Default 0.4.
            min_duration: Minimum frames between cuts. Default 0 (no minimum).

        Returns:
            List of timestamps (seconds) where scene cuts were detected.
        """
        result = self._call("scriptDetectScenes", bin_clip_id, threshold, min_duration)
        if isinstance(result, list):
            return [float(t) for t in result]
        if isinstance(result, str) and result:
            return [float(t) for t in result.split("\n") if t]
        return []

    # ── Fill Frame ─────────────────────────────────────────────────────

    def fill_frame(self, clip_id: int) -> bool:
        """Scale-to-fill a timeline clip (remove black bars, center crop).

        Reads source resolution via MLT, calculates qtblend rect, applies effect.
        Returns True on success.
        """
        result = self._call("scriptFillFrame", clip_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── AEP Import ────────────────────────────────────────────────────

    def import_aep_preset(self, aep_file_path: str, preset_name: str = "") -> str:
        """Import an After Effects .aep preset as a Kdenlive effect group.

        Parses the binary AEP file, maps AE effects to MLT equivalents,
        and saves the result as a custom effect-group XML in Kdenlive's
        effects directory.

        Args:
            aep_file_path: Absolute path to the .aep file.
            preset_name: Human-readable name for the preset.
                         If empty, derived from the filename.

        Returns:
            Path to the saved XML file on success,
            or a string starting with "ERROR:" on failure.
        """
        result = self._call("scriptImportAepPreset", aep_file_path, preset_name)
        return result if isinstance(result, str) else str(result)

    # ── Preview / Frame Rendering ─────────────────────────────────────

    def render_bin_frame(self, bin_id: str, frame: int, width: int,
                         height: int, output_path: str) -> str:
        """Render a single frame from a bin clip to a JPEG file.

        Returns the output path on success, empty string on failure.
        """
        result = self._call("scriptRenderBinFrame",
                            bin_id, frame, width, height, output_path)
        return result if isinstance(result, str) else ""

    def render_timeline_frame(self, frame: int, width: int,
                              height: int, output_path: str) -> str:
        """Render a composited timeline frame to a JPEG file.

        Returns the output path on success, empty string on failure.
        """
        result = self._call("scriptRenderTimelineFrame",
                            frame, width, height, output_path)
        return result if isinstance(result, str) else ""

    def capture_window(self, max_size: int, output_path: str) -> str:
        """Capture a screenshot of the Kdenlive GUI window.

        Uses QWidget::grab() internally — works on Windows, Linux, macOS.

        Returns the output path on success, empty string on failure.
        """
        result = self._call("scriptCaptureWindow", max_size, output_path)
        return result if isinstance(result, str) else ""

    def get_panel_geometries(self) -> list[dict]:
        """Get bounding boxes of all dock panels in the Kdenlive window.

        Returns a list of dicts with keys: name, title, x, y, width, height, visible.
        Coordinates are relative to the main window.
        """
        result = self._call("scriptGetPanelGeometries")
        if isinstance(result, str) and result:
            try:
                return json.loads(result)
            except json.JSONDecodeError:
                return []
        return []

    def show_item_assets(self, item_id: int, mix: bool = False) -> bool:
        """Show an item's settings in the Effect/Composition Stack panel, as a click on it does.

        A clip shows its effects, a composition its parameters; ``mix=True`` shows the mix at the start of
        clip ``item_id`` (Kdenlive keeps a mix on the clip after the cut). The item becomes selected.
        False when there is no such item (or no mix). Needs fork scripting contract 6.
        """
        return bool(self._call("scriptShowItemAssets", int(item_id), bool(mix)))

    # ── UI parity (fork scripting contract 6) ─────────────────────────
    # A panel is a dock's objectName ("effect_stack", "timeremap", "mixer", ...; get_panel_geometries lists
    # them) or "" for the main window. A widget is addressed by its path from ui_tree. The calls send Qt events
    # to the widget: the system cursor and keyboard are not used. kdenlive_api.ui finds widgets in a tree.

    def ui_tree(self, panel: str = "") -> list[dict]:
        """The visible widgets of a panel, parents before children.

        Each widget: ``path`` (child indices from the panel, for ui_type / ui_click / ui_trigger_action),
        ``class``, ``name`` (objectName), ``text`` (spin box, line edit, combo box, label or button text; a
        slider's value), ``tip``, ``checked`` (checkable buttons), ``current`` (the checked action of a menu
        button, e.g. the keyframe interpolation), ``enabled`` (only when False), ``x``, ``y``, ``w``, ``h``
        (relative to the panel). Numbers are shown in Kdenlive's locale (e.g. "51,02%"). UiError for an
        unknown panel.
        """
        raw = self._call("scriptUiTree", panel)
        data = json.loads(raw) if isinstance(raw, str) and raw else []
        if isinstance(data, dict):
            raise UiError(str(data.get("error", data)))
        return data

    @staticmethod
    def _ui_result(result) -> dict:
        r = dict(result) if isinstance(result, dict) else {}
        if str(r.get("ok", "")).lower() not in ("true", "1"):
            raise UiError(str(r.get("error", "no reply")))
        r["ok"] = True
        return r

    def ui_type(self, panel: str, path: str, text: str, enter: bool = True) -> dict:
        """Type ``text`` into the field at ``path`` (or the first visible field inside it), replacing its
        contents, then Return when ``enter``. Returns ``{"ok", "text", "class"}`` with the field's text after
        typing. Type numbers in Kdenlive's locale (a decimal comma in Polish). UiError when there is no
        visible, enabled field."""
        return self._ui_result(self._call("scriptUiType", panel, path, text, bool(enter)))

    def ui_click(self, panel: str, path: str) -> dict:
        """Click the middle of the widget at ``path`` (left button). The click runs after the reply, so a
        dialog it opens does not block the call: wait a moment before reading the result."""
        return self._ui_result(self._call("scriptUiClick", panel, path))

    def ui_trigger_action(self, panel: str, path: str, action: str) -> dict:
        """Trigger the action named ``action`` (its text without "&", case ignored, or its objectName) of the
        widget at ``path``: its own actions, its menu and sub-menus (e.g. "Cubic In" of the keyframe
        interpolation button). Runs after the reply. UiError lists the actions the widget has."""
        return self._ui_result(self._call("scriptUiTriggerAction", panel, path, action))

    def ui_show_panel(self, panel: str) -> bool:
        """Open the panel and bring its tab to the front, as a click on its tab does."""
        return bool(self._call("scriptUiShowPanel", panel))

    # ── Subtitles ──────────────────────────────────────────────────────

    def get_subtitles(self) -> list[dict]:
        """Get all subtitles as a list of dicts with id, layer, startFrame, endFrame, text."""
        result = self._call("scriptGetSubtitles")
        if isinstance(result, list):
            out = []
            for item in result:
                if isinstance(item, dict):
                    out.append(item)
                elif isinstance(item, list):
                    d = {}
                    for pair in item:
                        if isinstance(pair, tuple) and len(pair) == 2:
                            d[pair[0]] = pair[1]
                    if d:
                        out.append(d)
            return out
        return []

    def add_subtitle(self, start_frame: int, end_frame: int, text: str,
                     layer: int = 0) -> int:
        """Add a subtitle. Returns its ID or -1 on error."""
        result = self._call("scriptAddSubtitle", start_frame, end_frame, text, layer)
        return int(result) if isinstance(result, str) else result

    def edit_subtitle(self, subtitle_id: int, new_text: str) -> bool:
        """Edit subtitle text by ID."""
        result = self._call("scriptEditSubtitle", subtitle_id, new_text)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def move_subtitle(self, subtitle_id: int, new_start_frame: int) -> bool:
        """Move subtitle to a new start position (frames)."""
        result = self._call("scriptMoveSubtitle", subtitle_id, new_start_frame)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def resize_subtitle(self, subtitle_id: int, new_duration: int,
                        from_right: bool = True) -> bool:
        """Resize subtitle duration (frames). from_right=True extends end."""
        result = self._call("scriptResizeSubtitle", subtitle_id, new_duration, from_right)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def delete_subtitle(self, subtitle_id: int) -> bool:
        """Delete a subtitle by ID."""
        result = self._call("scriptDeleteSubtitle", subtitle_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def import_subtitle(self, file_path: str, offset: int = 0,
                        encoding: str = "UTF-8") -> bool:
        """Import a subtitle file (SRT/ASS/VTT/SBV)."""
        result = self._call("scriptImportSubtitle", file_path, offset, encoding)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def export_subtitles(self, file_path: str) -> bool:
        """Export subtitles to an .ass file. Returns True on success."""
        result = self._call("scriptExportSubtitles", file_path)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def speech_recognition(self) -> bool:
        """Open the speech recognition dialog (Whisper/VOSK)."""
        result = self._call("scriptSpeechRecognition")
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Subtitle Styles ───────────────────────────────────────────────

    def get_subtitle_styles(self, global_styles: bool = False) -> list[dict]:
        """Get all subtitle styles as a list of dicts.

        Args:
            global_styles: If True, return global styles; otherwise local (project) styles.
        """
        result = self._call("scriptGetSubtitleStyles", global_styles)
        if isinstance(result, list):
            out = []
            for item in result:
                if isinstance(item, dict):
                    out.append(item)
                elif isinstance(item, list):
                    d = {}
                    for pair in item:
                        if isinstance(pair, tuple) and len(pair) == 2:
                            d[pair[0]] = pair[1]
                    if d:
                        out.append(d)
            return out
        return []

    def set_subtitle_style(self, name: str, params: dict,
                           global_style: bool = False) -> bool:
        """Create or update a subtitle style.

        Args:
            name: Style name (e.g. "Default", "Accent").
            params: Dict of style properties (camelCase keys matching C++ property names).
            global_style: If True, modify global styles; otherwise local.
        """
        keys = list(params.keys())
        values = [str(v) for v in params.values()]
        result = self._call("scriptSetSubtitleStyle", name, keys, values, global_style)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def delete_subtitle_style(self, name: str,
                              global_style: bool = False) -> bool:
        """Delete a subtitle style. Cannot delete 'Default'."""
        result = self._call("scriptDeleteSubtitleStyle", name, global_style)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def set_subtitle_style_name(self, subtitle_id: int,
                                style_name: str) -> bool:
        """Assign a named style to a subtitle event."""
        result = self._call("scriptSetSubtitleStyleName", subtitle_id, style_name)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Groups ─────────────────────────────────────────────────────────

    def group_clips(self, item_ids: list[int]) -> int:
        """Group timeline items (clips/compositions).

        Args:
            item_ids: List of timeline item IDs to group (minimum 2).

        Returns:
            Group ID on success, -1 on failure.
        """
        result = self._call("scriptGroupClips", item_ids)
        return int(result) if isinstance(result, str) else result

    def ungroup_clips(self, item_id: int) -> bool:
        """Ungroup the topmost group containing the given item.

        All members are released from the group.
        """
        result = self._call("scriptUngroupClips", item_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def get_group_info(self, item_id: int) -> dict:
        """Get group information for a timeline item.

        Returns dict with keys: isInGroup, isGroup, rootId, groupType,
        members (list of {id, type, trackId, position}).
        """
        result = self._call("scriptGetGroupInfo", item_id)
        return self._result_to_dict(result)

    def remove_from_group(self, item_id: int) -> bool:
        """Remove a single item from its group, keeping the rest grouped."""
        result = self._call("scriptRemoveFromGroup", item_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Zones (timeline in/out points) ────────────────────────────────

    def get_zone(self) -> dict:
        """Get the current timeline zone (in/out points).

        Returns dict with keys: zoneIn, zoneOut (frame numbers).
        """
        result = self._call("scriptGetZone")
        return self._result_to_dict(result)

    def set_zone(self, in_frame: int, out_frame: int) -> bool:
        """Set the timeline zone (in/out points)."""
        result = self._call("scriptSetZone", in_frame, out_frame)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def set_zone_in(self, in_frame: int) -> bool:
        """Set the timeline zone in-point only."""
        result = self._call("scriptSetZoneIn", in_frame)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def set_zone_out(self, out_frame: int) -> bool:
        """Set the timeline zone out-point only."""
        result = self._call("scriptSetZoneOut", out_frame)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def extract_zone(self, in_frame: int, out_frame: int,
                     lift_only: bool = False) -> bool:
        """Extract (remove) content in the given zone.

        Args:
            in_frame: Zone start frame.
            out_frame: Zone end frame.
            lift_only: If True, lifts without ripple (leaves gap).
                       If False, ripple deletes (closes gap).
        """
        result = self._call("scriptExtractZone", in_frame, out_frame, lift_only)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Sequences (multi-timeline) ────────────────────────────────────

    def create_sequence(self, name: str, audio_tracks: int = -1,
                        video_tracks: int = -1,
                        parent_folder: str = "-1") -> str:
        """Create a new sequence (multi-timeline).

        Args:
            name: Sequence name.
            audio_tracks: Number of audio tracks (-1 = project default).
            video_tracks: Number of video tracks (-1 = project default).
            parent_folder: Bin folder ID (-1 = root).

        Returns the bin clip ID of the new sequence, or "-1" on failure.
        """
        result = self._call("scriptCreateSequence", name,
                            audio_tracks, video_tracks, parent_folder)
        return str(result) if result else "-1"

    def get_sequences(self) -> list[dict]:
        """Get all sequences in the project.

        Returns list of dicts with keys: uuid, name, duration, tracks, active.
        """
        result = self._call("scriptGetSequences")
        if isinstance(result, list):
            out = []
            for item in result:
                if isinstance(item, dict):
                    out.append(item)
                elif isinstance(item, list):
                    d = {}
                    for pair in item:
                        if isinstance(pair, tuple) and len(pair) == 2:
                            d[pair[0]] = pair[1]
                    if d:
                        out.append(d)
            return out
        return []

    def get_active_sequence(self) -> dict:
        """Get info about the currently active sequence.

        Returns dict with keys: uuid, name, duration, tracks.
        """
        result = self._call("scriptGetActiveSequence")
        if isinstance(result, dict):
            return result
        if isinstance(result, list):
            d = {}
            for pair in result:
                if isinstance(pair, tuple) and len(pair) == 2:
                    d[pair[0]] = pair[1]
            return d
        return {}

    def set_active_sequence(self, uuid: str) -> bool:
        """Switch to a sequence by its UUID.

        Args:
            uuid: Sequence UUID string (without braces).
        """
        result = self._call("scriptSetActiveSequence", uuid)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Proxy Clips ────────────────────────────────────────────────────

    def get_clip_proxy_status(self, bin_id: str) -> dict:
        """Get proxy status for a bin clip.

        Returns dict with keys: supportsProxy, hasProxy, proxyPath,
        originalUrl, isGenerating.
        """
        result = self._call("scriptGetClipProxyStatus", bin_id)
        return self._result_to_dict(result)

    def set_clip_proxy(self, bin_id: str, enabled: bool) -> bool:
        """Enable or disable proxy for a bin clip."""
        result = self._call("scriptSetClipProxy", bin_id, enabled)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def delete_clip_proxy(self, bin_id: str) -> bool:
        """Delete proxy file and disable proxy for a bin clip."""
        result = self._call("scriptDeleteClipProxy", bin_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def rebuild_clip_proxy(self, bin_id: str) -> bool:
        """Force regenerate proxy for a bin clip."""
        result = self._call("scriptRebuildClipProxy", bin_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Render ─────────────────────────────────────────────────────────

    def open_render_dialog(self) -> None:
        """Open Kdenlive's Render dialog with a script export prepared (the old scriptRender). Shows a window."""
        self._call("scriptRender", "")

    def render(self, preset: str, path: str, in_point: int | None = None, out_point: int | None = None,
               overwrite: bool = False, params: dict[str, str] | None = None) -> dict:
        """Put a render job in Kdenlive's own queue (Render dialog, jobs tab; abortable there), with no window.

        preset: a name from get_render_presets(). path: absolute output file; its folder must exist.
        in_point / out_point: first frame and first frame NOT rendered (as the zone); None = project start / end.
        overwrite: replace an existing file; without it an existing file raises.
        params: preset parameter overrides, e.g. {"crf": "18"}.
        The project is not changed (no undo step, not marked modified).
        Returns {"output": absolute path, "warning": text or ""}; raises RenderError with Kdenlive's reason.
        Then wait_for_render(path) or poll get_render_jobs().
        """
        keys = [str(k) for k in (params or {})]
        values = [str(v) for v in (params or {}).values()]
        r = self._call("scriptStartRender", preset, path, -1 if in_point is None else int(in_point),
                       -1 if out_point is None else int(out_point), bool(overwrite), keys, values)
        if not isinstance(r, dict):
            raise RenderError(f"unexpected reply from scriptStartRender: {r!r}")
        if str(r.get("ok")).lower() != "true":
            raise RenderError(str(r.get("error") or "render refused"))
        return {"output": str(r.get("output", path)), "warning": str(r.get("warning") or "")}

    def wait_for_render(self, path: str, timeout: float = 600, poll: float = 1.0) -> dict:
        """Wait until the job writing `path` is finished, error or aborted; return its get_render_jobs() entry.

        Polls at most every 0.5 s (poll is raised to 0.5). Raises TimeoutError with the last state, or
        RenderError if no job writes `path`.
        """
        poll = max(0.5, float(poll))
        end = time.monotonic() + timeout
        job: dict | None = None
        while True:
            job = self.find_render_job(path)
            if job is None:
                raise RenderError(f"no render job writes {path}")
            if job.get("state") in ("finished", "error", "aborted"):
                return job
            if time.monotonic() >= end:
                raise TimeoutError(f"render of {path} still {job.get('state')} at {job.get('progress')}% after {timeout} s")
            time.sleep(poll)

    def find_render_job(self, path: str) -> dict | None:
        """The newest get_render_jobs() entry for `path` (same file, case and slashes ignored), or None."""
        want = os.path.normcase(os.path.abspath(path))
        found = None
        for job in self.get_render_jobs():
            if os.path.normcase(os.path.abspath(str(job.get("path", "")))) == want:
                found = job
        return found

    # ── Selection ─────────────────────────────────────────────────────

    def get_selection(self) -> list[int]:
        """Get currently selected timeline item IDs."""
        result = self._call("scriptGetSelection")
        if not result:
            return []
        # Result is a list of ID values (as strings from D-Bus)
        if isinstance(result, list):
            return [int(x) for x in result if isinstance(x, (int, str)) and str(x).lstrip('-').isdigit()]
        return []

    def set_selection(self, ids: list[int]) -> bool:
        """Set selection to the given timeline item IDs."""
        if not ids:
            return self.clear_selection()
        result = self._call("scriptSetSelection", ids)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def add_to_selection(self, item_id: int, clear: bool = False) -> bool:
        """Add an item to the selection. If clear=True, replaces current selection."""
        result = self._call("scriptAddToSelection", item_id, clear)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def clear_selection(self) -> bool:
        """Clear the current selection."""
        result = self._call("scriptClearSelection")
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def select_all(self) -> bool:
        """Select all clips, compositions, and subtitles on the timeline."""
        result = self._call("scriptSelectAll")
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def select_current_track(self) -> bool:
        """Select all items on the currently active track."""
        result = self._call("scriptSelectCurrentTrack")
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def select_items_in_range(self, track_ids: list[int], start_frame: int, end_frame: int) -> bool:
        """Select items within a frame range on specified tracks."""
        result = self._call("scriptSelectItems", track_ids, start_frame, end_frame)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Render ────────────────────────────────────────────────────────

    def render_with_params(self, output_file: str, preset_name: str = "",
                           in_frame: int = -1, out_frame: int = -1,
                           params: dict[str, str] | None = None) -> bool:
        """Older form of render(): False instead of the reason, never overwrites. out_frame is the first frame
        NOT rendered.
        """
        try:
            self.render(preset_name, output_file, None if in_frame < 0 else in_frame,
                        None if out_frame < 0 else out_frame, overwrite=False, params=params)
            return True
        except RenderError:
            return False

    def get_render_presets(self) -> list[dict]:
        """Render presets: [{"name", "group", "extension", "editable": bool, "error": "" or why it cannot be used}]."""
        result = self._call("scriptGetRenderPresets")
        if not isinstance(result, list):
            return []
        out = []
        for p in result:
            if isinstance(p, dict):
                out.append({"name": str(p.get("name", "")), "group": str(p.get("group", "")),
                            "extension": str(p.get("extension", "")),
                            "editable": str(p.get("editable")).lower() == "true", "error": str(p.get("error") or "")})
        return out

    def get_render_jobs(self) -> list[dict]:
        """Jobs of Kdenlive's render queue (also shown in the Render dialog's jobs tab):
        [{"path", "state": waiting|running|finished|error|aborted, "progress": 0-100, "error", "message",
          "started", "finished" (ISO time or ""), "seconds"}]."""
        result = self._call("scriptGetRenderJobs")
        if not isinstance(result, list):
            return []
        jobs = []
        for j in result:
            if isinstance(j, dict):
                job = dict(j)
                job["progress"] = int(float(job.get("progress") or 0))
                job["seconds"] = float(job.get("seconds") or 0)
                jobs.append(job)
        return jobs

    def abort_render(self, path: str) -> None:
        """Abort the running job writing `path`, or take a waiting one out of the queue, with no confirmation
        window. Raises RenderError with the reason (e.g. no such job, already finished)."""
        r = self._call("scriptAbortRenderJob", path)
        if not isinstance(r, dict) or str(r.get("ok")).lower() != "true":
            raise RenderError(str(r.get("error") if isinstance(r, dict) else r) or "abort refused")

    def abort_render_job(self, output_path: str) -> bool:
        """Older form of abort_render(): False instead of the reason."""
        try:
            self.abort_render(output_path)
            return True
        except RenderError:
            return False

    # ── Project Profile ──────────────────────────────────────────────

    def set_project_profile(self, width: int, height: int,
                            fps_num: int, fps_den: int) -> bool:
        """Change project profile (resolution + FPS).

        Args:
            width: Frame width in pixels.
            height: Frame height in pixels.
            fps_num: FPS numerator (e.g. 25 for 25fps, 30000 for 29.97fps).
            fps_den: FPS denominator (e.g. 1 for 25fps, 1001 for 29.97fps).
        """
        result = self._call("scriptSetProjectProfile",
                            width, height, fps_num, fps_den)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    # ── Copy/Cut/Paste ───────────────────────────────────────────────

    def copy_clips(self) -> int:
        """Copy current selection to clipboard. Returns main clip ID or -1."""
        result = self._call("scriptCopyClips")
        return int(result) if isinstance(result, str) else (result if result else -1)

    def cut_clips(self) -> bool:
        """Cut current selection (copy + delete). Returns True on success."""
        result = self._call("scriptCutClips")
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)

    def paste_clips(self, position: int = -1, track_id: int = -1) -> bool:
        """Paste clipboard contents at position on track.

        Args:
            position: Frame position (-1 = playhead).
            track_id: Target track (-1 = active track).
        """
        result = self._call("scriptPasteClips", position, track_id)
        if isinstance(result, str):
            return result.lower() == "true"
        return bool(result)
