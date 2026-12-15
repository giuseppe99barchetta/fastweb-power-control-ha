"""Tests for the standalone command line helper."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import stat
import sys
from unittest.mock import Mock

import pytest

_PATH = Path(__file__).parents[1] / "tools" / "fastweb_power_control.py"
_SPEC = importlib.util.spec_from_file_location("fastweb_tool", _PATH)
tool = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tool)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_save_cookie_is_private_from_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without a later chmod, the file must already be private when it is written.
    monkeypatch.setattr(tool.os, "chmod", lambda *args, **kwargs: None)
    target = tmp_path / "session.cookie"

    tool.save_cookie(str(target), "FWB_RM=abc")

    assert target.read_text() == "FWB_RM=abc\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(tmp_path.iterdir()) == [target]


def test_read_cookie_rejects_multiline_values(tmp_path: Path) -> None:
    path = tmp_path / "cookie"
    path.write_text("Cookie: FWB_RM=abc\nX: y")
    with pytest.raises(tool.FastwebError):
        tool.read_cookie(str(path))
    path.write_text("Cookie: FWB_RM=abc")
    assert tool.read_cookie(str(path)) == "FWB_RM=abc"


def test_browser_is_not_opened_for_a_working_session(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    client.get_realtime.return_value = {"data": {"realtime": 123}}
    monkeypatch.setattr(tool, "FastwebClient", Mock(return_value=client))
    browser = Mock()
    monkeypatch.setattr(tool, "browser_cookie", browser)

    _, payload = tool.read_using_browser("edge", "user", "password", "PHPSESSID=valid", 15)
    assert payload["data"]["realtime"] == 123
    browser.assert_not_called()


def test_browser_exit_code_maps_to_typed_recaptcha(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(return_value=Mock(returncode=tool.BROWSER_CAPTCHA_EXIT))
    monkeypatch.setattr(tool.subprocess, "run", run)
    with pytest.raises(tool._API.RecaptchaRequired, match="requires reCAPTCHA"):
        tool.browser_cookie("edge", "user", "password")


def test_browser_renews_a_rejected_session_and_verifies_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_client = Mock()
    old_client.get_realtime.side_effect = tool._API.InvalidAuth("expired")
    new_client = Mock()
    new_client.verify_browser_session.return_value = {"data": {"realtime": 456}}
    factory = Mock(side_effect=[old_client, new_client])
    monkeypatch.setattr(tool, "FastwebClient", factory)
    browser = Mock(return_value="PHPSESSID=browser-session")
    monkeypatch.setattr(tool, "browser_cookie", browser)

    client, payload = tool.read_using_browser("edge", "user", "password", "PHPSESSID=old", 15)
    assert client is new_client
    assert payload["data"]["realtime"] == 456
    browser.assert_called_once_with("edge", "user", "password")
    factory.assert_called_with()
    new_client.verify_browser_session.assert_called_once_with("PHPSESSID=browser-session", 15)


def test_failed_browser_read_does_not_replace_the_session_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "session.cookie"
    tool.save_cookie(str(target), "PHPSESSID=existing")
    monkeypatch.setattr(sys, "argv", ["fastweb", "--cookie-file", str(target), "--browser", "edge"])
    monkeypatch.setattr(tool, "read_credentials", Mock(return_value=("user", "password")))
    monkeypatch.setattr(
        tool, "read_using_browser", Mock(side_effect=tool.FastwebError("unavailable"))
    )

    assert tool.main() == 1
    assert tool.read_cookie(str(target)) == "PHPSESSID=existing"
    assert list(tmp_path.iterdir()) == [target]
