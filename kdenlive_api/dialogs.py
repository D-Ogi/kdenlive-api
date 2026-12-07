"""Automatic handling of modal Kdenlive dialogs (Windows, UI Automation).

A modal dialog blocks every D-Bus call until somebody clicks it, so an unattended
agent hangs. This module finds such dialogs and answers the known ones with a safe
button. Unknown dialogs are never clicked: they are reported to the caller.

Policy (title without the " - Kdenlive" suffix -> button to press):
    File Recovery           -> No      (do not restore an auto-saved file)
    Project Already Opened  -> Cancel  (the project is open already; "Open Anyway" risks data loss)
    Splash Screen           -> Start Normally  (shown after a crash; "Reset Configuration" is never pressed)
    Save As / Open file dialogs (English and Polish titles) -> closed (= Cancel; nothing is written).
        Seen when a script saves an untitled project: the file dialog blocks every call.
    "Warning" asking to save a changed project (new/open/close project with unsaved changes)
                            -> Cancel  (the project stays open and unchanged; the call that asked fails,
                               the caller saves first or decides). Matched on the dialog text (TEXT_RULES).

Never pressed by any rule: "Reset Configuration", "Open Anyway", "Discard", "Delete", and anything that
writes or overwrites a file without a user request ("Save", "Overwrite", "Replace"). Such a dialog
stays open and is reported as unknown.
Switch off with the environment variable KDENLIVE_NO_DIALOG_GUARD=1.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from typing import Iterator

SAFE_BUTTONS: dict[str, str] = {
    "File Recovery": "No",
    "Project Already Opened": "Cancel",
    "Splash Screen": "Start Normally",  # "Kdenlive crashed on last start": never "Reset Configuration"
}
# "<close>": close the window (WindowPattern.Close), which for a file dialog is Cancel in any language
CLOSE = "<close>"
for _title in ("Save As", "Save File", "Open", "Open File", "Zapisywanie jako", "Zapisz jako", "Otwieranie", "Otwórz"):
    SAFE_BUTTONS[_title] = CLOSE
# (title, part of the dialog text, button) for generic titles such as "Warning"
TEXT_RULES: list[tuple[str, str, str]] = [
    ("Warning", "Do you want to save your changes", "Cancel"),
]
FORBIDDEN_BUTTONS = frozenset({"Reset Configuration", "Open Anyway", "Discard", "Delete", "Save", "Overwrite", "Replace"})

# PowerShell script: lists modal windows of kdenlive.exe, presses `$Press` map entries.
_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$A = [System.Windows.Automation.AutomationElement]
$S = [System.Windows.Automation.TreeScope]
$P = $A::NameProperty
$policy = ConvertFrom-Json $env:KDENLIVE_DIALOG_POLICY
$pids = @(Get-Process kdenlive | ForEach-Object { $_.Id })
$root = $A::RootElement
$wins = New-Object System.Collections.ArrayList
$wc = New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, [System.Windows.Automation.ControlType]::Window)
foreach ($w in $root.FindAll($S::Descendants, $wc)) {
  if ($pids -notcontains $w.Current.ProcessId) { continue }
  [void]$wins.Add($w)
}
$out = @()
foreach ($w in $wins) {
  $btnCond = New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button)
  $btns = $w.FindAll($S::Descendants, $btnCond)
  if ($btns.Count -eq 0) { continue }
  $menu = $w.FindFirst($S::Descendants, (New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, [System.Windows.Automation.ControlType]::MenuBar)))
  if ($menu) { continue }
  $title = $w.Current.Name -replace ' - Kdenlive$', ''
  # a dialog has a title and only a few buttons; the main window and its docks have neither
  if ($title -eq '' -or $btns.Count -gt 8) { continue }
  $texts = @()
  foreach ($t in $w.FindAll($S::Descendants, (New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, [System.Windows.Automation.ControlType]::Text)))) { $texts += $t.Current.Name }
  $names = @(); foreach ($b in $btns) { $names += $b.Current.Name }
  $pressed = $null
  if ($env:KDENLIVE_DIALOG_PRESS -eq '1') {
    $want = $policy.$title
    if (-not $want) {
      $joined = $texts -join ' '
      foreach ($r in (ConvertFrom-Json $env:KDENLIVE_DIALOG_TEXT_RULES)) {
        if ($r[0] -eq $title -and $joined.Contains($r[1])) { $want = $r[2]; break } }
    }
    $forbidden = ConvertFrom-Json $env:KDENLIVE_DIALOG_FORBIDDEN
    if ($want -eq '<close>') {
      $wp = $w.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern)
      if ($wp) { $wp.Close(); $pressed = $want }
    } elseif ($want -and ($forbidden -notcontains $want)) {
      foreach ($b in $btns) { if ($b.Current.Name -eq $want) {
        $b.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); $pressed = $want; break } }
    }
  }
  $out += [pscustomobject]@{ title = $title; text = ($texts -join ' '); buttons = $names; pressed = $pressed }
}
ConvertTo-Json -InputObject @($out) -Compress -Depth 4
"""


def _run(press: bool) -> list[dict]:
    if sys.platform != "win32":
        return []
    env = dict(os.environ)
    env["KDENLIVE_DIALOG_POLICY"] = json.dumps(SAFE_BUTTONS)
    env["KDENLIVE_DIALOG_FORBIDDEN"] = json.dumps(sorted(FORBIDDEN_BUTTONS))
    env["KDENLIVE_DIALOG_PRESS"] = "1" if press else "0"
    env["KDENLIVE_DIALOG_TEXT_RULES"] = json.dumps(TEXT_RULES)
    # Policy sanity: a rule may never press a forbidden button.
    assert not FORBIDDEN_BUTTONS & (set(SAFE_BUTTONS.values()) | {r[2] for r in TEXT_RULES})
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return []
    text = (proc.stdout or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    return data if isinstance(data, list) else [data]


def list_dialogs() -> list[dict]:
    """Modal dialogs of Kdenlive right now: title, text, buttons. Presses nothing."""
    return _run(press=False)


def dismiss_known() -> list[dict]:
    """Answer known dialogs with their safe button. Returns every dialog found;
    `pressed` is the button pressed, or None for an unknown dialog (left open)."""
    return _run(press=True)


@contextlib.contextmanager
def dialog_guard(delay: float = 3.0, interval: float = 2.0) -> Iterator[None]:
    """While the body runs longer than `delay` seconds, look for known dialogs
    every `interval` seconds and answer them. No-op off Windows or when
    KDENLIVE_NO_DIALOG_GUARD=1."""
    if sys.platform != "win32" or os.environ.get("KDENLIVE_NO_DIALOG_GUARD") == "1":
        yield
        return
    done = threading.Event()

    def watch() -> None:
        if done.wait(delay):
            return
        while not done.is_set():
            dismiss_known()
            if done.wait(interval):
                return

    t = threading.Thread(target=watch, name="kdenlive-dialog-guard", daemon=True)
    t.start()
    try:
        yield
    finally:
        done.set()
