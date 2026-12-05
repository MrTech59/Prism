from app.services import coder


def test_host_dir_slug():
    assert coder._host_dir("my-project") == "/opt/prism-coder/my-project"
    assert coder._host_dir("") == "/opt/prism-coder/default"
    assert coder._host_dir("../evil") == "/opt/prism-coder/..evil"


def test_host_dir_allowed_absolute():
    assert coder._host_dir("/opt/prism-audit/sproutshield") == "/opt/prism-audit/sproutshield"
    assert coder._host_dir("/opt/prism-workspace") == "/opt/prism-workspace"


def test_host_dir_rejects_outside():
    for bad in ("/etc", "/root", "/opt/other", "/opt/prism-coder/../x"):
        try:
            coder._host_dir(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad} should have been rejected")
