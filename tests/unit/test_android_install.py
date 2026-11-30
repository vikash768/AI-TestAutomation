import subprocess
from unittest.mock import Mock

import pytest
from appium import webdriver

from qaplatform.app import device, mobile
from qaplatform.app.build import BuildInfo
from qaplatform.config import Settings


@pytest.fixture
def android_startup(monkeypatch):
    monkeypatch.setattr(device, "ensure_appium", Mock())
    target = mobile.MobileDevice("avd:QA_AVD", "QA_AVD", "emulator", "phone", "ready", "emulator-5554")
    monkeypatch.setattr(device, "ensure_android_device", Mock(return_value=target))
    monkeypatch.setattr(device, "_adb", Mock(return_value="/host/bin/adb"))
    install = Mock(return_value=subprocess.CompletedProcess([], 0, "Performing Streamed Install\nSuccess\n", ""))
    driver = Mock(current_package="com.example.test")
    remote = Mock(return_value=driver)
    monkeypatch.setattr(device.subprocess, "run", install)
    monkeypatch.setattr(webdriver, "Remote", remote)
    return install, remote


@pytest.mark.parametrize("package, activity", [("com.example.test", ".MainActivity"), ("", "")])
def test_android_installs_supplied_apk_before_starting_appium(android_startup, tmp_path, package, activity):
    install, remote = android_startup
    calls = Mock()
    calls.attach_mock(install, "install")
    calls.attach_mock(remote, "remote")
    apk = str(tmp_path / "release build.apk")
    events = Mock()
    build = BuildInfo(platform="android", kind="apk", path=apk, app_id=package, activity=activity)
    app = device.AppDevice(Settings(artifacts_dir=tmp_path), build, tmp_path, events)

    app.start()

    install.assert_called_once_with(
        ["/host/bin/adb", "-s", "emulator-5554", "install", "-r", apk],
        capture_output=True,
        text=True,
        timeout=device.APK_INSTALL_TIMEOUT_S,
    )
    assert [call[0] for call in calls.mock_calls[:2]] == ["install", "remote"]
    caps = remote.call_args.kwargs["options"].to_capabilities()
    assert caps["appium:udid"] == "emulator-5554"
    assert caps["appium:noReset"] is True and caps["appium:fullReset"] is False
    if package and activity:
        assert caps["appium:appPackage"] == package
        assert caps["appium:appActivity"] == activity
        assert "appium:app" not in caps
    else:
        assert caps["appium:app"] == apk
    assert build.app_id == "com.example.test"
    events.assert_any_call("install", "APK installed on Android device emulator-5554")


def test_android_installed_id_does_not_install_an_apk(android_startup, tmp_path):
    install, remote = android_startup
    build = BuildInfo(platform="android", kind="installed", app_id="com.example.test")
    app = device.AppDevice(Settings(artifacts_dir=tmp_path), build, tmp_path, Mock())

    app.start()

    install.assert_not_called()
    caps = remote.call_args.kwargs["options"].to_capabilities()
    assert caps["appium:appPackage"] == "com.example.test"
    assert "appium:app" not in caps


@pytest.mark.parametrize("failure", ["INSTALL_FAILED_UPDATE_INCOMPATIBLE", "timeout"])
def test_failed_install_never_starts_the_appium_session(android_startup, tmp_path, failure):
    install, remote = android_startup
    if failure == "timeout":
        install.side_effect = subprocess.TimeoutExpired("adb install", device.APK_INSTALL_TIMEOUT_S)
        message = "timed out"
    else:
        install.return_value = subprocess.CompletedProcess([], 1, "", failure)
        message = failure
    build = BuildInfo(platform="android", kind="apk", path=str(tmp_path / "release.apk"))
    app = device.AppDevice(Settings(artifacts_dir=tmp_path), build, tmp_path, Mock())

    with pytest.raises(RuntimeError, match=message):
        app.start()

    install.assert_called_once()
    remote.assert_not_called()


def test_android_does_not_fall_back_when_explicit_device_is_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(mobile, "android_adb", lambda: "/host/bin/adb")
    monkeypatch.setattr(mobile, "_emulator", lambda adb: None)
    monkeypatch.setattr(mobile, "_android_devices", lambda adb, emulator: [
        mobile.MobileDevice("serial:emulator-5554", "Running emulator", "emulator", "phone", "ready", "emulator-5554"),
    ])

    with pytest.raises(RuntimeError, match="selected Android device is no longer available"):
        mobile.ensure_android_device(tmp_path, Mock(), key="serial:emulator-5556")


def test_android_boots_emulator_from_configured_sdk_when_adb_is_a_wrapper(monkeypatch, tmp_path):
    sdk = tmp_path / "android-sdk"
    emulator = sdk / "emulator" / "emulator"
    emulator.parent.mkdir(parents=True)
    emulator.touch()
    adb = "/homebrew/bin/adb"
    monkeypatch.setenv("ANDROID_HOME", str(sdk))
    monkeypatch.setattr(mobile, "android_adb", lambda: adb)
    other_avd = ("emulator-5554", "device", "Other")
    chosen_avd = ("emulator-5556", "device", "QA")
    monkeypatch.setattr(mobile, "_android_connections", Mock(side_effect=[[other_avd], [other_avd, chosen_avd]]))
    monkeypatch.setattr(mobile, "_running_avd", lambda adb, serial: "QA_AVD" if serial == "emulator-5556" else "Other_AVD")
    output = Mock(side_effect=["QA_AVD\nOther_AVD", "1"])
    monkeypatch.setattr(mobile, "_optional_output", output)
    boot = Mock(return_value=Mock(poll=Mock(return_value=None)))
    monkeypatch.setattr(mobile.subprocess, "Popen", boot)

    target = mobile.ensure_android_device(tmp_path / "logs", Mock(), key="avd:QA_AVD")

    assert target.udid == "emulator-5556"
    assert boot.call_args.args[0] == [str(emulator), "-avd", "QA_AVD", "-no-snapshot-save"]
    assert output.call_args.args[0] == [adb, "-s", "emulator-5556", "shell", "getprop", "sys.boot_completed"]
