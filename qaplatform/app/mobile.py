"""Discover and prepare the exact Android or iOS target selected for a run."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

DEVICE_ID = re.compile(r"[A-Za-z0-9\[][A-Za-z0-9_.:%+\[\]-]{0,127}")
AVD_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,127}")
IOS_RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-"
BOOT_TIMEOUT_S = 240


@dataclass(frozen=True)
class MobileDevice:
    key: str
    name: str
    kind: str
    form_factor: str
    state: str
    udid: str = ""
    version: str = ""

    @property
    def selectable(self) -> bool:
        return self.state in ("ready", "stopped", "booting")

    def to_dict(self) -> dict:
        return {**asdict(self), "selectable": self.selectable}


def _output(args: list[str], timeout: float = 10) -> str:
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=timeout).stdout.strip()


def _optional_output(args: list[str], timeout: float = 4) -> str:
    try:
        return _output(args, timeout)
    except (OSError, subprocess.SubprocessError):
        return ""


def _android_sdk_dirs() -> list[Path]:
    configured = [Path(value).expanduser() for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT") if (value := os.environ.get(key))]
    return [*configured, Path.home() / "Library/Android/sdk"]


def android_adb() -> str:
    if adb := shutil.which("adb"):
        return adb
    for sdk in _android_sdk_dirs():
        candidate = sdk / "platform-tools" / "adb"
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("Install Android SDK platform-tools on the worker to find Android devices.")


def _emulator(adb: str) -> str | None:
    for sdk in [*_android_sdk_dirs(), Path(adb).resolve().parent.parent]:
        candidate = sdk / "emulator" / "emulator"
        if candidate.is_file():
            return str(candidate)
    return shutil.which("emulator")


def _android_connections(adb: str) -> list[tuple[str, str, str]]:
    devices = []
    for line in _output([adb, "devices", "-l"], 20).splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2 or not DEVICE_ID.fullmatch(parts[0]):
            continue
        serial, state, *details = parts
        model = next((item.removeprefix("model:").replace("_", " ") for item in details if item.startswith("model:")), "")
        devices.append((serial, state, model))
    return devices


def _running_avd(adb: str, serial: str) -> str:
    # The emulator console answers with the name followed by an OK line.
    lines = _optional_output([adb, "-s", serial, "emu", "avd", "name"]).splitlines()
    return lines[0] if len(lines) == 2 and lines[1] == "OK" and AVD_NAME.fullmatch(lines[0]) else ""


def _read_ini(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return {}
    values = {}
    for line in lines:
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip()
    return values


def _screen_size(width: str, height: str, density: str) -> str:
    try:
        smaller = min(int(width), int(height))
        dpi = int(density)
    except (TypeError, ValueError):
        return "unknown"
    if smaller <= 0 or dpi <= 0:
        return "unknown"
    return "tablet" if smaller * 160 >= dpi * 600 else "phone"


def _avd_details(name: str) -> tuple[str, str]:
    roots = [Path(value).expanduser() / "avd" for key in ("ANDROID_EMULATOR_HOME", "ANDROID_USER_HOME")
             if (value := os.environ.get(key))]
    if avd_home := os.environ.get("ANDROID_AVD_HOME"):
        roots.insert(0, Path(avd_home).expanduser())
    for root in [*roots, Path.home() / ".android/avd"]:
        reference = _read_ini(root / f"{name}.ini")
        directory = Path(reference["path"]).expanduser() if reference.get("path") else root / f"{name}.avd"
        config = _read_ini(directory / "config.ini")
        if config:
            shape = _screen_size(config.get("hw.lcd.width", ""), config.get("hw.lcd.height", ""), config.get("hw.lcd.density", ""))
            api = re.search(r"android-(\d+)", config.get("image.sysdir.1", ""))
            return shape, f"API {api[1]}" if api else ""
    return "unknown", ""


def _connected_shape(adb: str, serial: str) -> str:
    # If Android reports an override, the final size and density are the effective values.
    sizes = re.findall(r"(\d+)x(\d+)", _optional_output([adb, "-s", serial, "shell", "wm", "size"]))
    densities = re.findall(r":\s*(\d+)", _optional_output([adb, "-s", serial, "shell", "wm", "density"]))
    return _screen_size(*sizes[-1], densities[-1]) if sizes and densities else "unknown"


def _android_devices(adb: str, emulator: str | None) -> list[MobileDevice]:
    devices = []
    avds: dict[str, MobileDevice] = {}
    for serial, state, model in _android_connections(adb):
        virtual = serial.startswith("emulator-")
        name = _running_avd(adb, serial) if virtual else ""
        status = {"device": "ready", "unauthorized": "unauthorized", "offline": "offline"}.get(state, "unavailable")
        if name and status == "offline":
            status = "booting"
        if name:
            form_factor, version = _avd_details(name)
            target = MobileDevice(f"avd:{name}", name, "emulator", form_factor, status, serial, version)
            if name not in avds or target.state == "ready":
                avds[name] = target
        else:
            form_factor = _connected_shape(adb, serial) if state == "device" else "unknown"
            devices.append(MobileDevice(f"serial:{serial}", model or serial, "emulator" if virtual else "device", form_factor, status, serial))
    if emulator:
        for name in _optional_output([emulator, "-list-avds"], 15).splitlines():
            if not AVD_NAME.fullmatch(name) or name in avds:
                continue
            form_factor, version = _avd_details(name)
            avds[name] = MobileDevice(f"avd:{name}", name, "emulator", form_factor, "stopped", version=version)
    return [*devices, *avds.values()]


def discover_android_devices() -> list[MobileDevice]:
    adb = android_adb()
    return _android_devices(adb, _emulator(adb))


def _ios_shape(model: str) -> str:
    model = model.casefold()
    return "tablet" if "ipad" in model else "phone" if "iphone" in model or "ipod" in model else "unknown"


def discover_ios_devices() -> list[MobileDevice]:
    if sys.platform != "darwin":
        raise RuntimeError("iOS device discovery requires Xcode on a Mac worker.")
    simulators = []
    connected = []
    failures = []
    try:
        runtimes = json.loads(_output(["xcrun", "simctl", "list", "devices", "available", "--json"], 20))["devices"]
        for runtime, devices in runtimes.items():
            if not runtime.startswith(IOS_RUNTIME):
                continue
            version = runtime.removeprefix(IOS_RUNTIME).replace("-", ".")
            for device in devices:
                udid, name = device.get("udid", ""), device.get("name", "")
                if not (DEVICE_ID.fullmatch(udid) and name and device.get("isAvailable", True)):
                    continue
                state = {"Booted": "ready", "Shutdown": "stopped", "Booting": "booting"}.get(device.get("state"), "unavailable")
                simulators.append(MobileDevice(f"simulator:{udid}", name, "simulator", _ios_shape(device.get("deviceTypeIdentifier") or name), state, udid, version))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError) as exc:
        failures.append(exc)
    try:
        for device in json.loads(_output(["xcrun", "xcdevice", "list", "--timeout", "3"], 12)):
            if device.get("simulator") or device.get("platform") != "com.apple.platform.iphoneos":
                continue
            udid, name = device.get("identifier", ""), device.get("name", "")
            if not (DEVICE_ID.fullmatch(udid) and name):
                continue
            state = "ready" if device.get("available") else "unavailable"
            connected.append(MobileDevice(f"device:{udid}", name, "device", _ios_shape(device.get("modelCode") or name), state,
                                          udid, device.get("operatingSystemVersion", "").split(" ", 1)[0]))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError) as exc:
        failures.append(exc)
    if len(failures) == 2:
        raise RuntimeError("iOS devices are unavailable. Check Xcode and its active developer directory on the Mac worker.") from failures[0]
    return [*connected, *simulators]


def _select(devices: list[MobileDevice], key: str, platform: str) -> MobileDevice:
    if key:
        selected = next((device for device in devices if device.key == key), None)
        if selected is None or not selected.selectable:
            raise RuntimeError(f"The selected {platform} device is no longer available. Refresh the device list and check its connection.")
        return selected
    available = sorted((device for device in devices if device.selectable), key=lambda d: (d.state != "ready", d.name.casefold()))
    if not available:
        raise RuntimeError(f"No {platform} test target is ready. Connect an authorized device or configure a virtual device on the worker.")
    return available[0]


def ensure_android_device(log_dir: Path, events, key: str = "") -> MobileDevice:
    adb = android_adb()
    emulator = _emulator(adb)
    selected = _select(_android_devices(adb, emulator), key, "Android")
    if selected.kind == "device":
        return selected
    process = None
    log_path = log_dir / "emulator.log"
    if selected.state == "stopped":
        if emulator is None:
            raise RuntimeError("Install the Android Emulator on the worker to start the selected AVD.")
        events("launch", f"Starting Android emulator {selected.name}")
        log_dir.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as log:
            process = subprocess.Popen([emulator, "-avd", selected.name, "-no-snapshot-save"], stdout=log,
                                       stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.monotonic() + BOOT_TIMEOUT_S
    while time.monotonic() < deadline:
        for serial, state, _ in _android_connections(adb):
            if state != "device" or not serial.startswith("emulator-"):
                continue
            matched = _running_avd(adb, serial) == selected.name if selected.key.startswith("avd:") else serial == selected.udid
            if matched and _optional_output([adb, "-s", serial, "shell", "getprop", "sys.boot_completed"]) == "1":
                return replace(selected, udid=serial, state="ready")
        if process is not None and process.poll() not in (None, 0):
            raise RuntimeError(f"Android emulator {selected.name} exited during startup. See {log_path}.")
        time.sleep(2)
    raise RuntimeError(f"Android emulator {selected.name} did not finish booting. See {log_path}.")


def ensure_ios_device(events, key: str = "", build_target: str = "") -> MobileDevice:
    devices = discover_ios_devices()
    compatible_kind = {"simulator": "simulator", "device": "device"}.get(build_target)
    if not key and compatible_kind:
        devices = [device for device in devices if device.kind == compatible_kind]
    selected = _select(devices, key, "iOS")
    if compatible_kind and selected.kind != compatible_kind:
        if selected.kind == "simulator":
            raise ValueError("Use an iOS Simulator .app build or an installed app bundle ID for this simulator.")
        raise ValueError("Use a signed iOS device build or an installed app bundle ID for this iPhone or iPad.")
    if selected.kind == "simulator" and selected.state != "ready":
        events("launch", f"Starting iOS simulator {selected.name}")
        try:
            _output(["xcrun", "simctl", "bootstatus", selected.udid, "-b"], BOOT_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"iOS simulator {selected.name} did not finish booting. Check the simulator in Xcode.") from exc
        return replace(selected, state="ready")
    return selected
