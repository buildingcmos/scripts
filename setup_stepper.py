#!/usr/bin/env python3
"""Set up the Hacker Fab Stepper V2 software on this PC: stage firmware, config.toml and checks.

Run it from the stepper folder after `uv sync`, with the stage Arduino and the camera plugged in:

    uv run scripts/setup_stepper.py              standard V2 stage (no homing sensors)
    uv run scripts/setup_stepper.py --sensors    stage with homing sensors / limit switches
    uv run scripts/setup_stepper.py --check      report only; change nothing

Steps:
  1. Stage: finds the Arduino. Flashes GRBL with flash_grbl.py if the board isn't running it
     (or with --reflash), then makes sure the stage's $ settings match the stepper README.
  2. Camera: lists Basler cameras through pypylon, or tests the FLIR camera or webcam you pick.
  3. Projector (Windows): checks for a second display, its resolution and its scale.
  4. config.toml: copied from default.toml the first time; then the stage port, homing and
     camera are filled in. Comments and every other setting in the file are kept.

Safe to rerun. Exit code 0: everything checked out. 2: finished, but something needs
attention (listed at the end). 1: stopped on an error.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
import flash_grbl as fg  # noqa: E402  (same folder)

DEFAULT_TOML = REPO / "default.toml"
CAMERA_TYPES = ("basler", "flir", "webcam")
PROJECTOR_SIZE = (1920, 1080)  # the DLPDLCR471TPEVM's DMD; the GUI fills the projector window
TI_VENDOR_ID = 0x0451          # the projector's DLPC controller, for [projector] dlpc_enabled
FLIR_MODULE = REPO / "src" / "camera" / "flir" / "flir_camera.py"

say, step, info, Fail = fg.say, fg.step, fg.info, fg.Fail


class Report:
    """What each step found, printed at the end. ok: True good, False needs attention, None info."""

    def __init__(self):
        self.rows: list[tuple[str, bool | None, str]] = []

    def add(self, area: str, ok: bool | None, message: str) -> None:
        self.rows.append((area, ok, message))

    def problems(self) -> int:
        return sum(ok is False for _, ok, _ in self.rows)

    def show(self) -> None:
        step("Summary")
        for area, ok, message in self.rows:
            mark = {True: "OK   ", False: "CHECK", None: "  -  "}[ok]
            info(f"{mark} {area:<9} {message}")


def ask(question: str, default: bool, assume_default: bool) -> bool:
    """Yes/no question; the default when there's no terminal or with --yes."""
    if assume_default:
        return default
    hint = "[Y/n]" if default else "[y/N]"
    try:
        answer = input(f"   {question} {hint} ").strip().lower()
    except EOFError:
        return default
    return default if not answer else answer.startswith("y")


# ------------------------------------------------------------------------------- stage

def read_board(port: str) -> dict | None:
    """GRBL's version, build options and $ settings, or None if the board isn't running GRBL.
    Raises Fail if the port can't be opened at all."""
    grbl = fg.Grbl(port)
    try:
        try:
            grbl.start(just_flashed=False)
        except Fail:
            return None
        ver, options = grbl.build_info()
        return {"ver": ver, "options": options, "settings": grbl.settings()}
    finally:
        grbl.close()


def setup_stage(args, report: Report) -> tuple[str | None, bool | None]:
    """Flash and configure the stage. Returns (port, homing) for config.toml; None = leave as is."""
    try:
        port = fg.pick_port(args.port)
    except Fail as e:
        info(str(e).replace("\n", "\n   "))
        report.add("Stage", False, "Arduino not found or not picked (see above); fix that and rerun")
        return None, None

    step(f"Checking the stage on {port}")
    try:
        board = read_board(port)
    except Fail as e:
        info(str(e).replace("\n", "\n   "))
        report.add("Stage", False, f"couldn't open {port} (in use by another program?)")
        return None, None

    sensors = args.sensors
    if board is None:
        info("Not running GRBL yet.")
    else:
        info(f"GRBL {board['ver']} (build options: {board['options'] or 'none'})")
        homing_build = "V" not in board["options"] and board["settings"].get(22) == "1"
        if sensors is None:
            sensors = homing_build and ask(
                "This board is set up for homing sensors. Keep homing on?", True, args.yes)
    sensors = bool(sensors)

    if args.check:
        if board is None:
            report.add("Stage", False, f"{port} isn't running GRBL: rerun without --check to flash it")
            return port, None
        expected = fg.STAGE_SETTINGS + (fg.HOMING_SETTINGS if sensors else fg.NO_HOMING_SETTINGS)
        differ = [n for n, v, _ in expected if not fg.same_value(board["settings"].get(n), v)]
        if sensors and "V" in board["options"]:
            report.add("Stage", False, "homing needs the sensors build of GRBL: rerun with --sensors")
        elif differ:
            report.add("Stage", False, "settings differ from the README: " +
                       ", ".join(f"${n}" for n in differ) + " (rerun without --check)")
        else:
            report.add("Stage", True, f"GRBL {board['ver']} on {port}, settings match the README")
        return port, sensors

    reason = None
    if board is None:
        reason = "the board isn't running GRBL"
    elif args.reflash:
        reason = "--reflash"
    elif sensors and "V" in board["options"]:
        reason = "homing sensors need the sensors build"
    if reason:
        step(f"Flashing GRBL: {reason}")
        code = fg.main(["--port", port, "--no-config-hint"] + (["--sensors"] if sensors else []))
        if code != 0:
            report.add("Stage", False, "flashing failed (see the errors above)")
            return port, None
        report.add("Stage", True, f"GRBL flashed on {port}, settings written" +
                   (" (homing on)" if sensors else ""))
        return port, sensors

    expected = fg.STAGE_SETTINGS + (fg.HOMING_SETTINGS if sensors else fg.NO_HOMING_SETTINGS)
    differ = [n for n, v, _ in expected if not fg.same_value(board["settings"].get(n), v)]
    if not differ:
        report.add("Stage", True, f"GRBL {board['ver']} on {port}, settings match the README")
        return port, sensors
    grbl = fg.Grbl(port)
    try:
        grbl.start(just_flashed=False)
        fg.write_settings(grbl, expected)
    except Fail as e:
        info(str(e).replace("\n", "\n   "))
        report.add("Stage", False, "couldn't write the stage settings (see above)")
        return port, sensors
    finally:
        grbl.close()
    report.add("Stage", True, f"GRBL {board['ver']} on {port}, updated " +
               ", ".join(f"${n}" for n in differ))
    return port, sensors


# ------------------------------------------------------------------------------ camera

def list_basler() -> tuple[list[str], str | None]:
    """Names of the Basler cameras pypylon sees, in the order the GUI's index counts them."""
    try:
        from pypylon import pylon
    except Exception as e:  # noqa: BLE001
        return [], f"pypylon isn't installed here ({e}); run this with uv run"
    try:
        devices = pylon.TlFactory.GetInstance().EnumerateDevices()
    except Exception as e:  # noqa: BLE001
        return [], f"pypylon couldn't list cameras: {e}"
    names = []
    for device in devices:
        try:
            names.append(f"{device.GetModelName()} (serial {device.GetSerialNumber()})")
        except Exception:  # noqa: BLE001
            names.append(device.GetFriendlyName())
    return names, None


def check_webcam(index: int) -> tuple[bool, str]:
    try:
        import cv2
    except Exception as e:  # noqa: BLE001
        return False, f"OpenCV isn't installed here ({e})"
    capture = cv2.VideoCapture(index)
    try:
        ok = capture.isOpened() and capture.read()[0]
    finally:
        capture.release()
    return (True, f"webcam {index} gives images") if ok else (False, f"no image from webcam {index}")


def check_flir() -> tuple[bool, str]:
    if not FLIR_MODULE.is_file():
        return False, "src/camera/flir is missing: it's a private submodule (see FLIR camera in the guide)"
    try:
        import PySpin  # noqa: F401
    except Exception as e:  # noqa: BLE001
        return False, f"PySpin isn't installed in this environment ({e})"
    return True, "FLIR driver module and PySpin found"


def setup_camera(args, current: dict, report: Report) -> dict | None:
    """Pick and check the camera. Returns {'type', 'index'} for config.toml."""
    step("Camera")
    basler, basler_error = list_basler()
    for i, name in enumerate(basler):
        info(f"Basler camera {i}: {name}")
    if not basler:
        info("No Basler camera found." + (f" ({basler_error})" if basler_error else ""))

    kind = args.camera
    index = args.camera_index
    if kind is None:
        if basler:
            kind = "basler"
        elif current.get("type") in ("flir", "webcam"):
            kind = current["type"]  # chosen earlier; keep it
        else:
            kind = "basler"  # the recommended camera; "none" stops the GUI at startup
    if index is None:
        if kind == current.get("type") and isinstance(current.get("index"), int):
            index = current["index"]
        else:
            index = 0
        if kind == "basler" and basler and index >= len(basler):
            index = 0

    if kind == "basler":
        if basler and index < len(basler):
            report.add("Camera", True, f"Basler {basler[index]} (index {index})")
        else:
            report.add("Camera", False, "no Basler camera: check it shows in pylon Viewer "
                       "(driver installed, USB 3.0 port), then rerun")
    elif kind == "webcam":
        ok, message = check_webcam(index)
        report.add("Camera", ok, message)
    else:
        ok, message = check_flir()
        report.add("Camera", ok, message)
    return {"type": kind, "index": index}


# --------------------------------------------------------------------------- projector

def list_displays() -> list[dict] | None:
    """Displays as Windows reports them: size in pixels, scale in percent, primary or not.
    None on other systems."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    shcore = ctypes.WinDLL("shcore")
    # Per-monitor DPI awareness, so sizes come back in real pixels and each display's own scale.
    # The thread-level call (Windows 10 1607+) works even if the process's mode is already fixed.
    try:
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        aware = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except AttributeError:
        aware = None
    if not aware:
        try:
            shcore.SetProcessDpiAwareness(2)
        except OSError:
            pass

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD),
                    ("szDevice", wintypes.WCHAR * 32)]

    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                   ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), enum_proc,
                                           wintypes.LPARAM]
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
    shcore.GetDpiForMonitor.argtypes = [wintypes.HMONITOR, ctypes.c_int,
                                        ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
    displays: list[dict] = []

    def callback(hmonitor, hdc, rect, data):
        mi = MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi)):
            dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
            scale = None
            if shcore.GetDpiForMonitor(hmonitor, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
                scale = round(dpi_x.value * 100 / 96)
            r = mi.rcMonitor
            displays.append({"name": mi.szDevice.replace("\\\\.\\", ""), "w": r.right - r.left,
                             "h": r.bottom - r.top, "scale": scale, "primary": bool(mi.dwFlags & 1)})
        return True

    user32.EnumDisplayMonitors(None, None, enum_proc(callback), 0)
    return displays


def check_projector(report: Report) -> None:
    step("Projector display")
    try:
        displays = list_displays()
    except Exception as e:  # noqa: BLE001
        report.add("Projector", None, f"couldn't read the display setup ({e})")
        return
    if displays is None:
        info("Skipped: this check runs on Windows.")
        report.add("Projector", None, "display check runs on Windows only")
        return
    for d in displays:
        scale = f"{d['scale']}%" if d["scale"] else "?"
        info(f"{d['name']}: {d['w']} x {d['h']}, scale {scale}" + ("  (main display)" if d["primary"] else ""))
    if len(displays) < 2:
        report.add("Projector", False, "one display only: connect the projector's HDMI and choose "
                   "Extend these displays in Windows display settings")
        return
    main = next((d for d in displays if d["primary"]), displays[0])
    others = [d for d in displays if d is not main]
    native = [d for d in others if (d["w"], d["h"]) == PROJECTOR_SIZE]
    if not native:
        sizes = ", ".join(f"{d['w']} x {d['h']}" for d in others)
        report.add("Projector", False, f"no second display at 1920 x 1080 (found {sizes}): set the "
                   "projector's resolution to 1920 x 1080 in Windows display settings")
        return
    projector = native[0]
    if projector["scale"] and main["scale"] and projector["scale"] != main["scale"]:
        report.add("Projector", False, f"{projector['name']} is at {projector['scale']}% scale and the main "
                   f"display at {main['scale']}%: make them match (100% on both is simplest), or Windows "
                   "resamples the pattern")
        return
    report.add("Projector", True, f"{projector['name']} at 1920 x 1080, same scale as the main display")


def check_projector_usb(report: Report) -> None:
    """Only when config.toml turns on [projector] dlpc_enabled (GUI sets the LED current over USB)."""
    try:
        import usb.core
    except Exception as e:  # noqa: BLE001
        report.add("Proj. USB", False, f"pyusb isn't installed here ({e})")
        return
    try:
        found = list(usb.core.find(find_all=True, idVendor=TI_VENDOR_ID))
    except usb.core.NoBackendError:
        report.add("Proj. USB", False, "dlpc_enabled is on, but pyusb has no USB backend (libusb) on "
                   "this PC; see https://github.com/pyusb/pyusb/blob/master/docs/faq.rst")
        return
    except Exception as e:  # noqa: BLE001
        report.add("Proj. USB", False, f"couldn't list USB devices ({e})")
        return
    if found:
        report.add("Proj. USB", True, f"TI projector controller found ({len(found)} device(s))")
    else:
        report.add("Proj. USB", False, "dlpc_enabled is on, but no TI projector controller is on USB")


# -------------------------------------------------------------------------- config.toml

_HEADER = re.compile(r"^\s*\[\s*([^\]\[]+?)\s*\]\s*(?:#.*)?$")


def toml_literal(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)  # a valid TOML basic string
    raise TypeError(f"can't write {value!r} to TOML")


def _split_value(rest: str) -> tuple[str, str]:
    """'"COM6"   # note' -> ('"COM6"', '   # note')."""
    if rest.startswith('"'):
        i = 1
        while i < len(rest):
            if rest[i] == "\\":
                i += 2
                continue
            if rest[i] == '"':
                i += 1
                break
            i += 1
        return rest[:i], rest[i:]
    if rest.startswith("'"):
        end = rest.find("'", 1)
        end = len(rest) if end < 0 else end + 1
        return rest[:end], rest[end:]
    hash_at = rest.find("#")
    token = (rest if hash_at < 0 else rest[:hash_at]).rstrip()
    return token, rest[len(token):]


def set_toml_value(text: str, section: str, key: str, value) -> str:
    """Set one key in one [section], keeping every other line, comment and line ending."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    start = end = None
    for i, line in enumerate(lines):
        match = _HEADER.match(line.rstrip("\r\n"))
        if match:
            if start is not None and end is None:
                end = i
            if start is None and match.group(1) == section:
                start = i
    literal = toml_literal(value)
    if start is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += newline
        lines += [newline, f"[{section}]{newline}", f"{key} = {literal}{newline}"]
        return "".join(lines)
    end = len(lines) if end is None else end
    key_line = re.compile(r"^(\s*)" + re.escape(key) + r"(\s*=\s*)(.*)$")
    for i in range(start + 1, end):
        body = lines[i].rstrip("\r\n")
        match = key_line.match(body)
        if match:
            _, trailing = _split_value(match.group(3))
            lines[i] = f"{match.group(1)}{key}{match.group(2)}{literal}{trailing}{lines[i][len(body):]}"
            return "".join(lines)
    lines.insert(start + 1, f"{key} = {literal}{newline}")
    return "".join(lines)


def parse_toml(text: str) -> dict:
    try:
        import tomllib  # Python 3.11+
        return tomllib.loads(text)
    except ModuleNotFoundError:
        import toml  # the stepper's own dependency on 3.10
        return toml.loads(text)


def update_config(path: Path, changes: dict, check_only: bool, report: Report) -> None:
    step(f"config.toml ({path})")
    created = not path.exists()
    if created and not DEFAULT_TOML.is_file():
        raise Fail(f"{DEFAULT_TOML} is missing; run this from the stepper repo.")
    original = (DEFAULT_TOML if created else path).read_bytes().decode("utf-8")
    text = original
    for (section, key), value in changes.items():
        if value is not None:
            text = set_toml_value(text, section, key, value)
    before, after = parse_toml(original), parse_toml(text)  # also proves the result is valid TOML
    lines = []
    for (section, key), value in changes.items():
        if value is None:
            continue
        old = before.get(section, {}).get(key)
        if after[section][key] != value:
            raise Fail(f"Couldn't set [{section}] {key} in {path.name}; edit it by hand.")
        if old != value or created:
            lines.append(f"[{section}] {key} = {toml_literal(value)}" + ("" if created else f"   (was {old!r})"))
    if check_only:
        if created:
            report.add("config", False, f"{path.name} doesn't exist yet: rerun without --check to create it")
        elif lines:
            for line in lines:
                info("would set " + line)
            report.add("config", False, f"{path.name} differs from what this PC has (rerun without --check)")
        else:
            report.add("config", True, f"{path.name} matches this PC")
        return
    if created:
        info(f"Created from {DEFAULT_TOML.name}.")
    for line in lines:
        info(line)
    if text != original or created:
        if not created:
            shutil.copyfile(path, path.with_name(path.name + ".bak"))
        path.write_bytes(text.encode("utf-8"))
        report.add("config", True, f"{path.name} {'created' if created else 'updated'}")
    else:
        info("Already up to date.")
        report.add("config", True, f"{path.name} already up to date")


# ---------------------------------------------------------------------------------- main

def parse_args(argv):
    p = argparse.ArgumentParser(description="Set up the Hacker Fab Stepper V2 software on this PC.")
    p.add_argument("--port", help="stage Arduino's serial port (default: auto-detect)")
    homing = p.add_mutually_exclusive_group()
    homing.add_argument("--sensors", dest="sensors", action="store_const", const=True,
                        help="stage has homing sensors/limit switches")
    homing.add_argument("--no-sensors", dest="sensors", action="store_const", const=False,
                        help="stage has no homing sensors (turns homing off on a board set up for them)")
    p.add_argument("--camera", choices=CAMERA_TYPES, help="camera type (default: Basler if one is found)")
    p.add_argument("--camera-index", type=int, help="which camera of that type, counting from 0")
    p.add_argument("--reflash", action="store_true", help="flash GRBL even if the board already runs it")
    p.add_argument("--check", action="store_true", help="report only; change nothing")
    p.add_argument("--config", default=str(REPO / "config.toml"), help="config file (default: config.toml)")
    p.add_argument("--yes", action="store_true", help="take the default answer to every question")
    p.add_argument("--no-next", action="store_true", help=argparse.SUPPRESS)  # install_windows.ps1 says what's next
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    if fg.serial is None:
        say("pyserial is missing. Run this from the stepper folder with: uv run scripts/setup_stepper.py")
        return 1
    config_path = Path(args.config).expanduser().resolve()
    report = Report()
    try:
        say(f"Stepper setup in {REPO} (Python {sys.version.split()[0]})" + ("  [check only]" if args.check else ""))
        current = {}
        source = config_path if config_path.exists() else DEFAULT_TOML
        if source.is_file():
            current = parse_toml(source.read_bytes().decode("utf-8"))
        port, homing = setup_stage(args, report)
        camera = setup_camera(args, current.get("camera", {}), report)
        check_projector(report)
        changes = {("stage", "enabled"): True if port else None, ("stage", "port"): port,
                   ("stage", "homing"): homing, ("camera", "type"): camera["type"],
                   ("camera", "index"): camera["index"]}
        update_config(config_path, changes, args.check, report)
        if config_path.exists() and parse_toml(config_path.read_bytes().decode("utf-8")).get(
                "projector", {}).get("dlpc_enabled"):
            check_projector_usb(report)
    except Fail as e:
        print(f"\nERROR: {e}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr, flush=True)
        return 130
    report.show()
    if not (args.check or args.no_next):
        step("Next")
        info("Start the GUI with the desktop shortcut, or: uv run src/gui.py")
        info(f"Pick {config_path.name} in the file dialog, then move the black projector window to the")
        info("projector: click it and press Windows+Shift+Left/Right Arrow.")
    return 2 if report.problems() else 0


if __name__ == "__main__":
    sys.exit(main())
