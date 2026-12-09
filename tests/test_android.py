import pytest

from app.services import android


def test_apk_path_accepts_allowed_roots():
    assert android._apk_host_path("/opt/prism-coder/app.apk") == "/opt/prism-coder/app.apk"
    assert android._apk_host_path("/opt/prism-workspace/build/app.apk") == "/opt/prism-workspace/build/app.apk"
    assert android._apk_host_path("/opt/prism-audit/x/y.apk") == "/opt/prism-audit/x/y.apk"


def test_apk_path_rejects_outside_and_traversal():
    for bad in ("/etc/passwd", "/root/x.apk", "/opt/other/x.apk",
                "/opt/prism-coder/../x.apk", "relative.apk", ""):
        with pytest.raises(ValueError):
            android._apk_host_path(bad)


def test_input_text_strips_shell_metachars():
    assert android._SAFE_TEXT.sub("", "hello; rm -rf / && $(whoami)") == "hello rm -rf /  whoami"
    assert android._SAFE_TEXT.sub("", "normal text 123!") == "normal text 123!"


def test_adb_command_construction():
    cmd = android._adb("shell", "echo hi")
    assert cmd.startswith("docker exec prism-android adb shell ")
    # multi-word commands stay a single quoted arg so the device shell sees them intact
    assert "'echo hi'" in cmd
