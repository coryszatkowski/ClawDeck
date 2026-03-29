"""Tests for Ghostty TTY resolution via CWD matching."""
from unittest.mock import patch, MagicMock
import subprocess


def test_build_tty_map_skips_none_ttys(controller):
    """_build_tty_map should skip windows with tty=None (unresolved Ghostty windows)."""
    def fake_get_ttys(app):
        if app == "Ghostty":
            return [
                {"x": 150, "y": 200, "w": 500, "h": 400, "tty": "ttys001"},
                {"x": 700, "y": 200, "w": 500, "h": 400, "tty": None},
            ]
        return []

    with patch.object(controller, '_get_app_window_ttys', side_effect=fake_get_ttys):
        with patch.object(controller, '_resolve_tty_cwd', return_value="/tmp"):
            controller._build_tty_map()

    for slot, tty in controller.slot_tty.items():
        assert tty is not None, f"Slot {slot} has None TTY"


def test_ghostty_returns_tty_via_cwd_match(controller):
    """Ghostty windows get TTY resolved by matching CWD from AppleScript
    against CWD from shell processes."""
    # AppleScript returns: bounds + working directory
    applescript_result = MagicMock()
    applescript_result.returncode = 0
    applescript_result.stdout = "100,200,900,700,/Users/cory/project-a\n300,200,1100,700,/Users/cory/project-b\n"

    # ps returns Ghostty child shells with their TTYs
    ps_result = MagicMock()
    ps_result.returncode = 0
    ps_result.stdout = "  501 ttys001\n  502 ttys002\n"

    # lsof returns CWD for each shell PID
    def lsof_side_effect(cmd, **kwargs):
        r = MagicMock()
        r.returncode = 0
        pid = cmd[cmd.index("-p") + 1]
        if pid == "501":
            r.stdout = "p501\nn/Users/cory/project-a\n"
        elif pid == "502":
            r.stdout = "p502\nn/Users/cory/project-b\n"
        else:
            r.stdout = ""
        return r

    def run_side_effect(cmd, **kwargs):
        if cmd[0] == "osascript":
            return applescript_result
        elif cmd[0] == "pgrep":
            r = MagicMock()
            r.returncode = 0
            r.stdout = "12345\n"
            return r
        elif cmd[0] == "ps":
            return ps_result
        elif cmd[0] == "lsof":
            return lsof_side_effect(cmd, **kwargs)
        return MagicMock(returncode=1, stdout="")

    with patch("subprocess.run", side_effect=run_side_effect):
        result = controller._get_app_window_ttys("Ghostty")

    assert len(result) == 2
    assert result[0]["tty"] == "ttys001"
    assert result[0]["x"] == 100
    assert result[0]["w"] == 800
    assert result[1]["tty"] == "ttys002"


def test_ghostty_duplicate_cwd_skips_second(controller):
    """When two Ghostty windows share the same CWD, only the first gets a TTY."""
    applescript_result = MagicMock()
    applescript_result.returncode = 0
    applescript_result.stdout = "100,200,900,700,/Users/cory/same-dir\n300,200,1100,700,/Users/cory/same-dir\n"

    ps_result = MagicMock()
    ps_result.returncode = 0
    ps_result.stdout = "  501 ttys001\n  502 ttys002\n"

    def lsof_side_effect(cmd, **kwargs):
        r = MagicMock()
        r.returncode = 0
        pid = cmd[cmd.index("-p") + 1]
        if pid == "501":
            r.stdout = "p501\nn/Users/cory/same-dir\n"
        elif pid == "502":
            r.stdout = "p502\nn/Users/cory/same-dir\n"
        return r

    def run_side_effect(cmd, **kwargs):
        if cmd[0] == "osascript":
            return applescript_result
        elif cmd[0] == "pgrep":
            r = MagicMock()
            r.returncode = 0
            r.stdout = "12345\n"
            return r
        elif cmd[0] == "ps":
            return ps_result
        elif cmd[0] == "lsof":
            return lsof_side_effect(cmd, **kwargs)
        return MagicMock(returncode=1, stdout="")

    with patch("subprocess.run", side_effect=run_side_effect):
        result = controller._get_app_window_ttys("Ghostty")

    # Both windows returned, but only one has a real TTY
    ttys_with_value = [w for w in result if w.get("tty")]
    assert len(ttys_with_value) == 1
    assert ttys_with_value[0]["tty"] == "ttys001"


def test_ghostty_no_windows_returns_empty(controller):
    """When Ghostty isn't running or has no windows, return empty list."""
    failed_result = MagicMock()
    failed_result.returncode = 1
    failed_result.stdout = ""

    with patch("subprocess.run", return_value=failed_result):
        result = controller._get_app_window_ttys("Ghostty")

    assert result == []


def test_ghostty_pgrep_fails_returns_empty(controller):
    """When pgrep can't find Ghostty process, return windows without TTYs."""
    applescript_result = MagicMock()
    applescript_result.returncode = 0
    applescript_result.stdout = "100,200,900,700,/Users/cory/project-a\n"

    def run_side_effect(cmd, **kwargs):
        if cmd[0] == "osascript":
            return applescript_result
        elif cmd[0] == "pgrep":
            r = MagicMock()
            r.returncode = 1
            r.stdout = ""
            return r
        return MagicMock(returncode=1, stdout="")

    with patch("subprocess.run", side_effect=run_side_effect):
        result = controller._get_app_window_ttys("Ghostty")

    # Window is returned but without TTY (tiling still works)
    assert len(result) == 1
    assert result[0].get("tty") is None
