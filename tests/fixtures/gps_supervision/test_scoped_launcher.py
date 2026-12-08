"""Exercise the installed desktop-entry resolver without starting a host unit."""
import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import pytest

HELPER = Path(__file__).resolve().parents[3] / "scripts/gps-island-app"
PAYLOAD = ["two words", "${HOME}", "$(: should stay literal);*"]


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    applications = tmp_path / "applications"
    applications.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    (applications / "gps-test.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=GPS Test\n"
        f"Path={tmp_path}\nExec=/usr/bin/true %F\nActions=Verify;\n"
        "[Desktop Action Verify]\nName=Verify\nExec=/usr/bin/true action %F\n")
    (applications / "gps-bus.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=GPS Bus\n"
        "DBusActivatable=true\nExec=/usr/bin/true\n")
    loader = importlib.machinery.SourceFileLoader("gps_island_app", str(HELPER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    sys.path.insert(1, module.UWSM_MODULES)
    from xdg import BaseDirectory
    monkeypatch.setattr(BaseDirectory, "xdg_data_dirs", [str(tmp_path)])
    return module


@pytest.mark.parametrize("action, prefix", [("", []), ("Verify", ["action"])])
def test_desktop_plan(launcher, tmp_path, action, prefix):
    command, = launcher.plan(["desktop", "gps-test", action, *PAYLOAD])
    assert command[:4] == ["/usr/bin/systemd-run", "--user", "--scope", "--expand-environment=no"]
    assert "--slice=app-graphical.slice" in command
    assert f"--working-directory={tmp_path}" in command
    assert command[command.index("--") + 1:] == ["/usr/bin/true", *prefix, *PAYLOAD]


@pytest.mark.parametrize("entry, action", [
    ("gps-bus", ""), ("gps-missing", ""), ("gps-test", "Missing"),
    ("../gps-test", ""), ("gps-test:bad", ""),
])
def test_desktop_plan_rejects_unsupported(launcher, entry, action):
    with pytest.raises((RuntimeError, ValueError, OSError)):
        launcher.plan(["desktop", entry, action])


def test_raw_plan_preserves_argv(launcher):
    command, = launcher.plan(["argv", "/usr/bin/true", *PAYLOAD])
    assert command[command.index("--") + 1:] == ["/usr/bin/true", *PAYLOAD]
