#!/usr/bin/env python3
"""Flash and configure GRBL for the Hacker Fab Lithography Stepper V2. No Arduino IDE needed.

Replaces "Arduino GRBL Installation" in the Stepper V2 build guide, plus the GRBL setup
in the hacker-fab/stepper README (the config.h edits and the $ settings).

Plug the stage Arduino in over USB (USB power is enough; the shield's 12 V can stay off), then,
from the stepper folder (setup_stepper.py runs this for you):

    uv run scripts/flash_grbl.py              standard V2 stage (no homing sensors)
    uv run scripts/flash_grbl.py --sensors    stage with homing sensors / limit switches
    uv run scripts/flash_grbl.py --check      only report what the board is running
    uv run scripts/flash_grbl.py --help       all options

Outside the repo, plain `python flash_grbl.py` works too, with pyserial installed.

What it does:
  1. Downloads arduino-cli 1.6.0 (checksum-verified) and the Arduino AVR core.
  2. Downloads the GRBL 1.1h source. With --sensors it makes the README's config.h edits:
     home X+Y then Z, and VARIABLE_SPINDLE off so the Z limit switch pin works.
  3. Compiles GRBL and flashes the Uno, with a read-back verify.
  4. Checks that the new GRBL answers, writes the stage's $ settings, and reads them back.

Needs Python 3.8+ and pyserial ("python -m pip install pyserial"; it's already in the
stepper's requirements.txt). The first run downloads about 75 MB into a cache folder
(about 375 MB unpacked, mostly the AVR compiler); later runs reuse it. Set GRBL_FLASH_CACHE
to put the cache somewhere else, or delete the folder to clean up.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from pathlib import Path

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # reported in main()
    serial = None

# ---------------------------------------------------------------------------------------
# Stage settings, from the hacker-fab/stepper README ("Runtime Configuration").
# Steps/mm assume CMU's stage: 8x microstepping (driver jumpers), 200 step/rev motors and
# 0.5 mm/rev micrometers. If yours differ, edit these and rerun with --skip-flash.
# ---------------------------------------------------------------------------------------
STAGE_SETTINGS = [
    (100, "3200", "X steps/mm"),
    (101, "3200", "Y steps/mm"),
    (102, "3200", "Z steps/mm"),
    (110, "120", "X max rate, mm/min"),
    (111, "120", "Y max rate, mm/min"),
    (112, "120", "Z max rate, mm/min"),
    (120, "5", "X acceleration, mm/s^2"),
    (121, "5", "Y acceleration, mm/s^2"),
    (122, "5", "Z acceleration, mm/s^2"),
    (130, "15", "X max travel, mm"),  # README: measure your travel and back off 0.1 mm
    (131, "15", "Y max travel, mm"),
    (132, "15", "Z max travel, mm"),
]

# Added with --sensors. $23=7 means all three switches are reached by moving in the
# negative direction (CMU's stage); clear the bit (X=1, Y=2, Z=4) for any axis that homes +.
HOMING_SETTINGS = [
    (22, "1", "homing on"),
    (23, "7", "homing direction invert mask"),
    (24, "10", "homing feed, mm/min"),
    (25, "50", "homing seek, mm/min"),
    (27, "0.5", "homing pull-off, mm"),
]

# Added without --sensors. GRBL keeps $ settings across reflashes, so turn homing off
# explicitly in case this board was set up for sensors before.
NO_HOMING_SETTINGS = [(22, "0", "homing off")]

# config.h lines for --sensors (README, "Build Configuration (Sensors Only)").
SENSOR_HOMING_DEFINES = (
    "#define HOMING_CYCLE_0 ((1<<X_AXIS)|(1<<Y_AXIS))  // Hacker Fab stepper: home X and Y\n"
    "#define HOMING_CYCLE_1 (1<<Z_AXIS)                // then Z\n"
)

GRBL_TAG = "v1.1h.20190825"
GRBL_ZIP_URL = "https://github.com/gnea/grbl/archive/refs/tags/" + GRBL_TAG + ".zip"
DEFAULT_FQBN = "arduino:avr:uno"
BAUD = 115200

ARDUINO_CLI_VERSION = "1.6.0"
ARDUINO_CLI_URL = "https://downloads.arduino.cc/arduino-cli/arduino-cli_{version}_{asset}"
# SHA-256 values from the release's 1.6.0-checksums.txt on GitHub.
ARDUINO_CLI_BUILDS = {
    ("Windows", "x86_64"): ("Windows_64bit.zip", "2769b9b282ce597db9679d8ec14d726d57004ca4205ef4d7a795bf36b6cdc9d8"),
    ("Windows", "arm64"): ("Windows_ARM64.zip", "ac31be09fcb5ca34af5450ba5a3106ea23394561d6a187cb9f4074756d18b0c6"),
    ("Darwin", "x86_64"): ("macOS_64bit.tar.gz", "af6a30cf5f57cc076b45fe55c6fd389440156f70706e7f8d3302a11a9fe32913"),
    ("Darwin", "arm64"): ("macOS_ARM64.tar.gz", "dc70f037fcbc8e7add892282bed5bab5eac317ff00bf0dd2f21e4a8e1d338a1c"),
    ("Linux", "x86_64"): ("Linux_64bit.tar.gz", "321ee249f44c78053234fec0f36101092bc6021bf24939e15e0cc2449c5ed250"),
    ("Linux", "arm64"): ("Linux_ARM64.tar.gz", "2ed4e1436bb3be1265966af8eba95dd25e28f3a9f92d0a58d371ed14dbaf550f"),
    ("Linux", "armv7"): ("Linux_ARMv7.tar.gz", "4936285be94c9327d8bc44124123789ed9bf6c0288bf826a4c2dd1ba98548667"),
}

# USB vendor IDs that an Uno or Uno clone shows up with.
USB_VENDORS = {
    0x2341: "Arduino",
    0x2A03: "Arduino",
    0x1A86: "CH340 USB-serial",
    0x0403: "FTDI USB-serial",
    0x10C4: "CP210x USB-serial",
}

BANNER = re.compile(r"Grbl\s+(\S+)\s+\['\$' for help\]")

UPLOAD_HELP = """Upload to {port} failed (avrdude's output is above). Things to try:
  - Close anything else using {port}: the Arduino IDE serial monitor, the stepper GUI, other terminals.
  - Make sure {port} is the stage Arduino: unplug it and see which port disappears.
  - "not in sync" or "not responding": unplug and replug the Arduino, then retry.
    Old Nano clones need --fqbn arduino:avr:nano:cpu=atmega328old.
  - Linux "Permission denied": sudo usermod -aG dialout $USER, then log out and back in."""


class Fail(Exception):
    """A problem to explain to the user; ends the run with exit code 1."""


class GrblError(Fail):
    """GRBL answered a command with error:N."""

    def __init__(self, command: str, code: str):
        super().__init__(f"GRBL answered {command!r} with {code}.")
        self.code = code


def say(msg=""):
    print(msg, flush=True)


def step(msg):
    say()
    say("== " + msg)


def info(msg):
    say("   " + msg)


# --------------------------------------------------------------------------- downloads

def cache_root() -> Path:
    if os.environ.get("GRBL_FLASH_CACHE"):
        return Path(os.environ["GRBL_FLASH_CACHE"]).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "grbl-flash"


def download(url: str, dest: Path, sha256: str | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    request = urllib.request.Request(url, headers={"User-Agent": "grbl-flash"})
    try:
        with urllib.request.urlopen(request, timeout=60) as resp, open(part, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            print("   downloading " + (f"{total / 1e6:.1f} MB:" if total else url.rsplit("/", 1)[-1]),
                  end="", flush=True)
            got = shown = 0
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                got += len(chunk)
                if total and got * 10 // total > shown:
                    shown = got * 10 // total
                    print(f" {shown * 10}%", end="", flush=True)
            say(" done")
    except OSError as e:  # URLError, timeouts, resets
        say()
        part.unlink(missing_ok=True)
        hint = ""
        if isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError) and sys.platform == "darwin":
            hint = ("\nPython from python.org on macOS needs its certificates installed: run "
                    '"Install Certificates.command" in your Python folder in Applications.')
        raise Fail(f"Download failed: {url}\n{e}{hint}") from None
    if sha256 and digest.hexdigest() != sha256:
        part.unlink()
        raise Fail(f"Checksum mismatch for {url}, so it wasn't used. Try again.")
    part.replace(dest)


def host_platform() -> tuple[str, str]:
    machine = platform.machine().lower()
    if machine in ("amd64", "x86_64", "x64"):
        arch = "x86_64"
    elif machine in ("arm64", "aarch64"):
        arch = "arm64"
    elif machine.startswith("armv7") or machine == "armv8l":
        arch = "armv7"
    else:
        arch = machine
    return platform.system(), arch


def get_arduino_cli(cache: Path) -> Path:
    system, arch = host_platform()
    if (system, arch) not in ARDUINO_CLI_BUILDS:
        raise Fail(f"This script has no arduino-cli build for {system} {arch}.")
    asset, sha256 = ARDUINO_CLI_BUILDS[(system, arch)]
    exe_name = "arduino-cli.exe" if system == "Windows" else "arduino-cli"
    exe = cache / ("arduino-cli-" + ARDUINO_CLI_VERSION) / exe_name
    if exe.is_file():
        return exe
    step(f"Getting arduino-cli {ARDUINO_CLI_VERSION} (one time)")
    archive = exe.parent / asset
    download(ARDUINO_CLI_URL.format(version=ARDUINO_CLI_VERSION, asset=asset), archive, sha256)
    part = exe.with_name(exe_name + ".part")
    if asset.endswith(".zip"):
        with zipfile.ZipFile(archive) as z, z.open(exe_name) as src, open(part, "wb") as dst:
            shutil.copyfileobj(src, dst)
    else:
        with tarfile.open(archive, "r:gz") as t:
            src = t.extractfile(exe_name)
            if src is None:
                raise Fail(f"{asset} has no {exe_name} in it.")
            with src, open(part, "wb") as dst:
                shutil.copyfileobj(src, dst)
        part.chmod(0o755)
    part.replace(exe)
    archive.unlink()
    return exe


class ArduinoCli:
    def __init__(self, exe: Path, home: Path):
        self.exe = exe
        self.home = home  # arduino-cli's own data folder, separate from any Arduino IDE install
        (home / "user").mkdir(parents=True, exist_ok=True)
        self.env = dict(os.environ)
        # An empty sketchbook of our own, so libraries from other projects can't end up in the build.
        self.env["ARDUINO_DIRECTORIES_USER"] = str(home / "user")
        self.env["ARDUINO_UPDATER_ENABLE_NOTIFICATION"] = "false"

    def _cmd(self, args) -> list[str]:
        return [str(self.exe), "--config-dir", str(self.home), "--no-color", *args]

    def run(self, *args: str) -> int:
        """Run with output straight to the console; return the exit code."""
        return subprocess.run(self._cmd(args), env=self.env).returncode

    def run_json(self, *args: str):
        """Run with --json; return (exit code, parsed output or None, raw output)."""
        p = subprocess.run(self._cmd([*args, "--json"]), env=self.env, capture_output=True,
                           encoding="utf-8", errors="replace")
        try:
            data = json.loads(p.stdout)
        except ValueError:
            data = None
        return p.returncode, data, p.stdout + p.stderr


def ensure_avr_core(cli: ArduinoCli) -> None:
    code, data, _ = cli.run_json("core", "list")
    platforms = (data or {}).get("platforms") or []
    if code == 0 and any(p.get("id") == "arduino:avr" and p.get("installed_version") for p in platforms):
        return
    step("Installing the Arduino AVR core: compiler + avrdude (one time)")
    if cli.run("core", "update-index") != 0:
        raise Fail("arduino-cli couldn't download the board index. Check the internet connection.")
    if cli.run("core", "install", "arduino:avr") != 0:
        raise Fail("arduino-cli couldn't install the Arduino AVR core.")
    shutil.rmtree(cli.home / "staging", ignore_errors=True)  # downloaded archives, now unpacked


# ------------------------------------------------------------------------- GRBL source

def find_grbl_lib(path: Path) -> Path | None:
    """The 'grbl' library folder of a GRBL source tree (the tree's root or the folder itself)."""
    for candidate in (path / "grbl", path):
        if ((candidate / "config.h").is_file() and (candidate / "grbl.h").is_file()
                and (candidate / "examples" / "grblUpload").is_dir()):
            return candidate
    return None


def grbl_version(lib: Path) -> str:
    text = (lib / "grbl.h").read_text(encoding="utf-8", errors="replace")
    version = re.search(r'#define\s+GRBL_VERSION\s+"([^"]+)"', text)
    build = re.search(r'#define\s+GRBL_VERSION_BUILD\s+"([^"]+)"', text)
    return (version.group(1) if version else "?") + ("." + build.group(1) if build else "")


def get_grbl_source(cache: Path) -> Path:
    root = cache / ("grbl-" + GRBL_TAG)
    lib = find_grbl_lib(root)
    if lib:
        return lib
    step("Downloading the GRBL 1.1h source (one time)")
    zip_path = cache / ("grbl-" + GRBL_TAG + ".zip")
    download(GRBL_ZIP_URL, zip_path)
    tmp = cache / ("grbl-" + GRBL_TAG + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    top = tmp.resolve()
    with zipfile.ZipFile(zip_path) as z:
        for name in z.namelist():
            target = (top / name).resolve()
            if target != top and top not in target.parents:
                raise Fail(f"Unexpected path in the GRBL download: {name}")
        z.extractall(tmp)
    found = [d for d in tmp.iterdir() if d.is_dir() and find_grbl_lib(d)]
    if len(found) != 1:
        raise Fail("The GRBL download doesn't look like GRBL source, so it wasn't used.")
    shutil.rmtree(root, ignore_errors=True)
    found[0].replace(root)
    shutil.rmtree(tmp, ignore_errors=True)
    zip_path.unlink()
    lib = find_grbl_lib(root)
    if not lib or not grbl_version(lib).startswith("1.1h"):
        raise Fail("The GRBL download isn't version 1.1h, so it wasn't used.")
    return lib


def apply_sensor_config(config_h: Path) -> None:
    """README "Build Configuration (Sensors Only)": home X+Y then Z, VARIABLE_SPINDLE off."""
    text = config_h.read_bytes().decode("utf-8", "surrogateescape")
    out, replaced_homing = [], False
    for line in text.splitlines(keepends=True):
        if re.match(r"\s*#define\s+HOMING_CYCLE_[01]\b", line):
            if not replaced_homing:
                out.append(SENSOR_HOMING_DEFINES)
                replaced_homing = True
            continue  # drop the original HOMING_CYCLE_0/1
        if re.match(r"\s*#define\s+VARIABLE_SPINDLE\b", line):
            line = "// " + line  # frees pin D11 for the Z limit switch
        out.append(line)
    if not replaced_homing:
        raise Fail(f"No active HOMING_CYCLE_0/1 defines in {config_h}; make the edits by hand.")
    config_h.write_bytes("".join(out).encode("utf-8", "surrogateescape"))


def variable_spindle_on(config_h: Path) -> bool:
    text = config_h.read_text(encoding="utf-8", errors="replace")
    return re.search(r"^\s*#define\s+VARIABLE_SPINDLE\b", text, re.M) is not None


def same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def build_grbl(cli: ArduinoCli, src_lib: Path, cache: Path, sensors: bool, fqbn: str):
    """Compile GRBL; return (hex file, version string, whether VARIABLE_SPINDLE is on)."""
    variant = "sensors" if sensors else "standard"
    work = cache / "build" / variant
    shutil.rmtree(work, ignore_errors=True)
    lib = work / "grbl"
    shutil.copytree(src_lib, lib, dirs_exist_ok=True)  # a copy to edit; the download stays untouched
    if sensors:
        apply_sensor_config(lib / "config.h")
    version = grbl_version(lib)
    step(f"Compiling GRBL {version} ({variant} config)")
    code, data, raw = cli.run_json(
        "compile", "--clean", "--fqbn", fqbn, "--library", str(lib),
        "--build-path", str(work / "build"), "--output-dir", str(work / "out"),
        str(lib / "examples" / "grblUpload"))
    if code != 0 or not data or not data.get("success"):
        details = ((data or {}).get("compiler_out", "") + (data or {}).get("compiler_err", "")) or raw
        say(details.strip()[-4000:])
        hint = ""
        if "bad cpu type" in details.lower():
            hint = "\nOn an Apple Silicon Mac the AVR compiler needs Rosetta: softwareupdate --install-rosetta"
        raise Fail("GRBL didn't compile (compiler output above)." + hint)
    result = data.get("builder_result") or {}
    used = [Path(lib_info.get("install_dir") or ".") for lib_info in result.get("used_libraries") or []
            if lib_info.get("name") == "grbl"]
    if not any(same_file(u, lib) for u in used):
        raise Fail("The build used a different GRBL library than the one prepared, so it won't be flashed.")
    hex_file = work / "out" / "grblUpload.ino.hex"
    if not hex_file.is_file():
        raise Fail(f"Compiled, but {hex_file} is missing.")
    for section in result.get("executable_sections_size") or []:
        if section.get("name") == "text":
            info(f"OK: {section.get('size')} of {section.get('max_size')} bytes of flash")
    return hex_file, version, variable_spindle_on(lib / "config.h")


def flash(cli: ArduinoCli, port: str, hex_file: Path, fqbn: str) -> None:
    step(f"Flashing {port} (about 10 s)")
    code = cli.run("upload", "--port", port, "--fqbn", fqbn, "--input-file", str(hex_file), "--verify")
    if code != 0:
        raise Fail(UPLOAD_HELP.format(port=port))
    info("Written and verified.")


# ------------------------------------------------------------------------- serial / GRBL

def describe(p) -> str:
    parts = []
    if p.description and p.description != "n/a":
        parts.append(p.description)
    if p.vid in USB_VENDORS and USB_VENDORS[p.vid] not in (p.description or ""):
        parts.append(USB_VENDORS[p.vid])
    if p.vid is not None:
        parts.append(f"USB {p.vid:04X}:{p.pid or 0:04X}")
    return ", ".join(parts)


def pick_port(requested: str | None) -> str:
    step("Finding the Arduino")
    if requested:
        info(f"Using {requested}")
        return requested
    ports = sorted(serial.tools.list_ports.comports(), key=lambda p: p.device)
    boards = [p for p in ports if p.vid in USB_VENDORS]
    if len(boards) == 1:
        info(f"{boards[0].device}  ({describe(boards[0])})")
        return boards[0].device
    if not boards:
        lines = ["No Arduino found on USB."]
        if ports:
            lines.append("Serial ports that are present (pick one with --port):")
            lines += [f"  {p.device}  {describe(p)}" for p in ports]
        else:
            lines.append("No serial ports at all. Check the USB cable (some are charge-only). "
                         "On Windows, a CH340-based clone may need the CH340 driver.")
        raise Fail("\n".join(lines))
    say("   More than one possible board:")
    for i, p in enumerate(boards, 1):
        say(f"     {i}. {p.device}  ({describe(p)})")
    try:
        choice = input(f"   Which is the stage Arduino? [1-{len(boards)}]: ").strip()
    except EOFError:
        choice = ""
    if not choice.isdigit() or not 1 <= int(choice) <= len(boards):
        raise Fail("No board picked. Rerun with --port, for example --port " + boards[0].device)
    return boards[int(choice) - 1].device


class Grbl:
    def __init__(self, port: str):
        self.port = port
        self.buffer = b""
        self.heard: list[str] = []
        error = None
        for _ in range(6):  # the port can stay busy for a moment after an upload
            try:
                self.ser = serial.Serial(port, BAUD, timeout=0.05)
                return
            except (serial.SerialException, OSError) as e:
                error = e
                time.sleep(0.5)
        raise Fail(f"Couldn't open {port}: {error}\n"
                   "Close anything else using it (Arduino IDE, the stepper GUI) and try again.")

    def close(self) -> None:
        self.ser.close()

    def _line(self, deadline: float) -> str | None:
        """Next line from the board, or None once the deadline passes."""
        while True:
            end = self.buffer.find(b"\n")
            if end >= 0:
                raw, self.buffer = self.buffer[:end], self.buffer[end + 1:]
                line = raw.decode("ascii", "backslashreplace").strip()
                if line:
                    self.heard.append(line)
                return line
            if time.monotonic() >= deadline:
                return None
            self.buffer += self.ser.read(max(1, self.ser.in_waiting))

    def _wait_for_banner(self, seconds: float) -> str | None:
        deadline = time.monotonic() + seconds
        while True:
            line = self._line(deadline)
            if line is None:
                return None
            match = BANNER.search(line)
            if match:
                return match.group(1)

    def _drain(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while self._line(deadline) is not None:
            pass

    def start(self, just_flashed: bool) -> str:
        """Wait for GRBL's startup banner; return the version it reports."""
        # Opening the port resets an Uno: its bootloader waits about a second, then GRBL boots.
        version = self._wait_for_banner(4.0)
        if version is None:
            self.ser.write(b"\x18")  # Ctrl-X: GRBL soft-resets and prints its banner again
            version = self._wait_for_banner(3.0)
        if version is None:
            heard = self.heard[:5]
            got = ("It sent:\n    " + "\n    ".join(heard)) if heard else f"It sent nothing at {BAUD} baud."
            if just_flashed:
                advice = "The upload went through but GRBL didn't start. Unplug and replug the Arduino, then run with --check."
            else:
                advice = ("If this is the stage Arduino, it isn't running GRBL yet: "
                          "run the script without --check or --skip-flash.")
            raise Fail(f"No GRBL banner from {self.port}. {got}\n{advice}")
        self._drain(0.3)  # e.g. [MSG:'$H'|'$X' to unlock] when homing is on
        return version

    def command(self, text: str, timeout: float = 5.0) -> list[str]:
        """Send one line; return what GRBL printed before 'ok'. Raises GrblError on error:N."""
        self.ser.write(text.encode("ascii") + b"\n")
        deadline = time.monotonic() + timeout
        lines = []
        while True:
            line = self._line(deadline)
            if line is None:
                raise Fail(f"GRBL didn't answer {text!r} within {timeout:.0f} s.")
            if line == "ok":
                return lines
            if line.startswith("error:"):
                raise GrblError(text, line)
            if line:
                lines.append(line)

    def build_info(self) -> tuple[str, str]:
        """$I: return (version.build, compile-time option letters)."""
        lines = self.command("$I")
        ver = next((x[5:-1].split(":")[0] for x in lines if x.startswith("[VER:")), "?")
        opt = next((x[5:-1] for x in lines if x.startswith("[OPT:")), "")
        return ver, opt.split(",")[0]

    def settings(self) -> dict[int, str]:
        current = {}
        for line in self.command("$$"):
            match = re.match(r"\$(\d+)=(\S+)", line)
            if match:
                current[int(match.group(1))] = match.group(2)
        return current


def same_value(have: str | None, want: str) -> bool:
    try:
        return have is not None and abs(float(have) - float(want)) <= 1e-6 * max(1.0, abs(float(want)))
    except ValueError:
        return False


def write_settings(grbl: Grbl, settings) -> None:
    step("Writing the stage settings")
    failed = []
    for num, value, label in settings:
        try:
            grbl.command(f"${num}={value}")
            info(f"{f'${num}={value}':<11} {label}")
        except GrblError as e:
            info(f"{f'${num}={value}':<11} {label}  -> {e.code}")
            failed.append(num)
    current = grbl.settings()
    wrong = [(n, v, current.get(n)) for n, v, _ in settings if not same_value(current.get(n), v)]
    if failed or wrong:
        lines = [f"  ${n}: wanted {v}, board has {have}" for n, v, have in wrong]
        raise Fail("Some settings didn't stick:\n" + "\n".join(lines or ["  (see errors above)"]) +
                   "\nGRBL's error codes: https://github.com/gnea/grbl/blob/master/doc/csv/error_codes_en_US.csv")
    info(f"All {len(settings)} read back correctly.")


def check_settings(grbl: Grbl, sensors: bool, options: str) -> None:
    current = grbl.settings()
    sensors = sensors or current.get(22) == "1"
    if sensors and "V" in options:
        info("Homing is on, but this GRBL has VARIABLE_SPINDLE built in, so it reads Z limit from D12,")
        info("not the shield's Z endstop pin (D11). Reflash with --sensors.")
    expected = STAGE_SETTINGS + (HOMING_SETTINGS if sensors else NO_HOMING_SETTINGS)
    step("Settings vs. the stepper README" + (" (with sensors)" if sensors else ""))
    off = 0
    for num, value, label in expected:
        have = current.get(num, "missing")
        ok = same_value(have, value)
        off += not ok
        info(f"{f'${num}={have}':<15} {label}" + ("" if ok else f"   <- README: {value}"))
    if off:
        info(f"{off} differ. To write the README values: flash_grbl.py --skip-flash{' --sensors' if sensors else ''}")
    else:
        info("All match.")


# ----------------------------------------------------------------------------------- main

def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Flash and configure GRBL for the Hacker Fab Lithography Stepper V2.",
        epilog="The $ settings come from STAGE_SETTINGS at the top of this file; edit them if your stage differs.")
    p.add_argument("--port", help="serial port, e.g. COM6 or /dev/ttyACM0 (default: auto-detect)")
    p.add_argument("--sensors", action="store_true",
                   help="stage has homing sensors/limit switches: homing build and homing settings")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="only report what the board is running; change nothing")
    mode.add_argument("--skip-flash", action="store_true", help="board already runs GRBL: only write the $ settings")
    mode.add_argument("--skip-settings", action="store_true", help="flash GRBL but leave the $ settings alone")
    p.add_argument("--fqbn", default=DEFAULT_FQBN, help=f"board type for arduino-cli (default {DEFAULT_FQBN})")
    p.add_argument("--grbl-src", metavar="DIR", help="build from a local GRBL source folder instead of 1.1h")
    p.add_argument("--no-config-hint", action="store_true", help=argparse.SUPPRESS)  # setup_stepper.py writes config.toml
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    if serial is None:
        say("This script needs pyserial. Install it with:")
        say(f'    "{sys.executable}" -m pip install pyserial')
        return 1
    grbl = None
    try:
        port = pick_port(args.port)
        built = None
        if not (args.check or args.skip_flash):
            cache = cache_root()
            info(f"Cache folder: {cache}")
            cli = ArduinoCli(get_arduino_cli(cache), cache / "arduino")
            ensure_avr_core(cli)
            if args.grbl_src:
                src = find_grbl_lib(Path(args.grbl_src).expanduser())
                if src is None:
                    raise Fail(f"{args.grbl_src} doesn't look like GRBL source (no grbl/config.h).")
            else:
                src = get_grbl_source(cache)
            hex_file, version, spindle_on = build_grbl(cli, src, cache, args.sensors, args.fqbn)
            flash(cli, port, hex_file, args.fqbn)
            built = (version, spindle_on)
            time.sleep(0.5)

        step(f"Checking GRBL on {port}")
        grbl = Grbl(port)
        grbl.start(just_flashed=built is not None)
        ver, options = grbl.build_info()
        info(f"GRBL {ver} is running (build options: {options or 'none'})")
        if built and (ver != built[0] or ("V" in options) != built[1]):
            raise Fail("The board isn't reporting the GRBL that was just built. Unplug it, replug, and rerun.")

        if args.check:
            check_settings(grbl, args.sensors, options)
            return 0
        if not args.skip_settings:
            write_settings(grbl, STAGE_SETTINGS + (HOMING_SETTINGS if args.sensors else NO_HOMING_SETTINGS))

        step("Done")
        if not args.no_config_hint:
            info("In the stepper software's config.toml, under [stage]:")
            info(f'    port = "{port}"')
            info(f"    homing = {'true' if args.sensors else 'false'}")
        return 0
    except Fail as e:
        print(f"\nERROR: {e}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr, flush=True)
        return 130
    finally:
        if grbl:
            grbl.close()


if __name__ == "__main__":
    sys.exit(main())
