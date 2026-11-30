"""Publish local device choices for the API container from the native worker."""
from __future__ import annotations

import atexit
import json
import logging
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from qaplatform.app.mobile import discover_android_devices, discover_ios_devices
from qaplatform.heartbeat import _alive, heartbeat_dir

REFRESH_SECONDS = 10
MAX_AGE_SECONDS = 60
logger = logging.getLogger(__name__)


def _catalog_dir(artifacts_dir: Path, platform: str) -> Path:
    return heartbeat_dir(artifacts_dir) / f"{platform}-devices"


def _publish(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump({"ts": time.time(), **data}, file)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def start_mobile_catalog(artifacts_dir: Path, platform: str) -> None:
    discover = {"android": discover_android_devices, "ios": discover_ios_devices}[platform]
    path = _catalog_dir(artifacts_dir, platform) / f"{socket.gethostname()}-{os.getpid()}.json"
    stop = threading.Event()

    def refresh() -> None:
        while not stop.is_set():
            try:
                devices = sorted(discover(), key=lambda d: (d.form_factor, d.name.casefold(), d.version, d.key))
                snapshot = {"available": True, "devices": [device.to_dict() for device in devices], "message": ""}
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                logger.debug("Could not discover %s mobile targets", platform, exc_info=True)
                message = str(exc) if isinstance(exc, RuntimeError) else "Device discovery failed. Check the SDK and devices on the worker."
                snapshot = {"available": False, "devices": [], "message": message}
            if not stop.is_set():
                try:
                    _publish(path, snapshot)
                except OSError:
                    logger.warning("Could not publish %s devices", platform, exc_info=True)
            stop.wait(REFRESH_SECONDS)

    def cleanup() -> None:
        stop.set()
        path.unlink(missing_ok=True)

    threading.Thread(target=refresh, name=f"{platform}-device-catalog", daemon=True).start()
    atexit.register(cleanup)


def read_mobile_catalog(artifacts_dir: Path, platform: str, host: str = "") -> dict:
    records = []
    for path in _catalog_dir(artifacts_dir, platform).glob("*.json"):
        if path.is_symlink():
            continue
        try:
            beat = json.loads((heartbeat_dir(artifacts_dir) / path.name).read_text(encoding="utf-8"))
            worker = beat["host"]
            if not isinstance(worker, str) or not worker or (host and host != worker):
                continue
            if platform not in beat.get("platforms", []) or not _alive(beat, 30):
                continue
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            timestamp = float(snapshot["ts"])
            if not 0 <= time.time() - timestamp <= MAX_AGE_SECONDS or not isinstance(snapshot["devices"], list):
                continue
            devices = [device for device in snapshot["devices"]
                       if isinstance(device, dict) and isinstance(device.get("key"), str) and isinstance(device.get("name"), str)]
            records.append((timestamp, path.name, {"available": snapshot["available"] is True, "host": worker,
                                                   "devices": devices, "message": snapshot.get("message", "")}))
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            continue
    if records:
        return max(records)[2]
    return {"available": False, "host": "", "devices": [], "message": "Start the native worker and refresh the device list."}
