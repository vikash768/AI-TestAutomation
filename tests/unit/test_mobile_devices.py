import json
import plistlib
from unittest.mock import Mock

import pytest
from appium import webdriver

from qaplatform.app import device, mobile
from qaplatform.app.build import resolve_build
from qaplatform.config import Settings


def test_android_discovery_classifies_profiles_and_shows_device_authorization(monkeypatch, tmp_path):
    monkeypatch.setenv("ANDROID_AVD_HOME", str(tmp_path))
    for name, width, height, density in (("Phone", 1080, 2400, 420), ("Tablet", 1600, 2560, 320)):
        directory = tmp_path / f"{name}.avd"
        directory.mkdir()
        (directory / "config.ini").write_text(f"hw.lcd.width={width}\nhw.lcd.height={height}\nhw.lcd.density={density}\n")
    monkeypatch.setattr(mobile, "_output", Mock(return_value="List of devices attached\nphysical-01\tunauthorized\n"))
    monkeypatch.setattr(mobile, "_optional_output", Mock(return_value="Phone\nTablet"))

    found = {d.key: d for d in mobile._android_devices("adb", "emulator")}

    assert found["avd:Phone"].form_factor == "phone"
    assert found["avd:Tablet"].form_factor == "tablet"
    assert found["avd:Tablet"].state == "stopped" and found["avd:Tablet"].selectable
    assert found["serial:physical-01"].kind == "device"
    assert found["serial:physical-01"].state == "unauthorized" and not found["serial:physical-01"].selectable


def test_ios_discovery_splits_simulators_and_physical_devices(monkeypatch):
    monkeypatch.setattr(mobile.sys, "platform", "darwin")
    simulators = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-18-4": [
        {"udid": "fixture-ipad", "name": "QA iPad", "state": "Shutdown", "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPad-A16"},
        {"udid": "fixture-iphone", "name": "QA iPhone", "state": "Booted"},
    ]}}
    devices = [{"identifier": "paired-phone", "name": "Custom name", "simulator": False,
                "platform": "com.apple.platform.iphoneos", "modelCode": "iPhone13,2",
                "available": True, "operatingSystemVersion": "18.4 (22E240)"}]
    monkeypatch.setattr(mobile, "_output", Mock(side_effect=[json.dumps(simulators), json.dumps(devices)]))

    found = {d.key: d for d in mobile.discover_ios_devices()}

    assert (found["simulator:fixture-ipad"].form_factor, found["simulator:fixture-ipad"].state) == ("tablet", "stopped")
    assert (found["simulator:fixture-iphone"].form_factor, found["simulator:fixture-iphone"].state) == ("phone", "ready")
    assert (found["device:paired-phone"].form_factor, found["device:paired-phone"].version) == ("phone", "18.4")


@pytest.mark.parametrize("kind", ["simulator", "device"])
def test_ios_launch_uses_exact_target_and_only_boots_simulators(kind, monkeypatch, tmp_path):
    target = mobile.MobileDevice(f"{kind}:chosen", "Chosen iPad", kind, "tablet", "stopped" if kind == "simulator" else "ready",
                                 "chosen", "18.4")
    other = mobile.MobileDevice("simulator:other", "Other iPhone", "simulator", "phone", "ready", "other", "18.2")
    monkeypatch.setattr(mobile, "discover_ios_devices", lambda: [other, target])
    output = Mock()
    monkeypatch.setattr(mobile, "_output", output)
    monkeypatch.setattr(device, "ensure_appium", Mock())
    remote = Mock()
    monkeypatch.setattr(webdriver, "Remote", remote)
    build_path = tmp_path / "Fixture.app"
    build_path.mkdir()
    with (build_path / "Info.plist").open("wb") as file:
        plistlib.dump({"CFBundleIdentifier": "com.example.ios", "CFBundleSupportedPlatforms": [
            "iPhoneSimulator" if kind == "simulator" else "iPhoneOS",
        ]}, file)
    build = resolve_build(str(build_path), "ios")
    assert build.extra["ios_target"] == kind

    settings = Settings(artifacts_dir=tmp_path, ios_simulator_wda_path=str(tmp_path / "Runner.app"),
                        ios_wda_xcode_config=str(tmp_path / "WDA.xcconfig"), ios_wda_bundle_id="com.example.wda")
    app = device.AppDevice(settings, build, tmp_path, Mock(), device_key=target.key)
    app.start()

    if kind == "simulator":
        output.assert_called_once_with(["xcrun", "simctl", "bootstatus", "chosen", "-b"], mobile.BOOT_TIMEOUT_S)
    else:
        output.assert_not_called()
    caps = remote.call_args.kwargs["options"].to_capabilities()
    assert caps["appium:udid"] == "chosen"
    assert caps["appium:deviceName"] == "Chosen iPad"
    assert caps["appium:platformVersion"] == "18.4"
    assert caps["appium:app"] == str(build_path)
    if kind == "device":
        assert caps["appium:xcodeConfigFile"] == settings.ios_wda_xcode_config
        assert caps["appium:updatedWDABundleId"] == settings.ios_wda_bundle_id
        assert "appium:prebuiltWDAPath" not in caps
    else:
        assert "appium:xcodeConfigFile" not in caps and "appium:updatedWDABundleId" not in caps
        assert caps["appium:usePreinstalledWDA"] is True and caps["appium:prebuiltWDAPath"] == settings.ios_simulator_wda_path


def test_ios_rejects_device_build_for_simulator_before_boot(monkeypatch):
    monkeypatch.setattr(mobile, "discover_ios_devices", lambda: [
        mobile.MobileDevice("simulator:chosen", "QA iPhone", "simulator", "phone", "stopped", "chosen"),
        mobile.MobileDevice("device:other", "Other iPhone", "device", "phone", "ready", "other"),
    ])
    output = Mock()
    monkeypatch.setattr(mobile, "_output", output)

    with pytest.raises(ValueError, match=r"iOS Simulator \.app"):
        mobile.ensure_ios_device(Mock(), "simulator:chosen", "device")
    output.assert_not_called()
