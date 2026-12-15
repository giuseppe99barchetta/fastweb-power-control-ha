#!/usr/bin/env python3
"""Standalone compatibility CLI for the Home Assistant integration client."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

_API_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components/fastweb_power_control/api.py"
)
_SPEC = importlib.util.spec_from_file_location("fastweb_power_control_api", _API_PATH)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError("Fastweb client not found")
_API = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_API)
FastwebClient = _API.FastwebClient
FastwebError = _API.FastwebError
BROWSER_CAPTCHA_EXIT = 3


def read_cookie(path: str | None) -> str:
    cookie = (
        Path(path).read_text(encoding="utf-8").strip()
        if path
        else os.getenv("FASTWEB_COOKIE", "")
    )
    if cookie.lower().startswith("cookie:"):
        cookie = cookie.split(":", 1)[1].strip()
    if "\r" in cookie or "\n" in cookie:
        raise FastwebError("the cookie must be stored on one line")
    return cookie


def read_credentials(path: str | None) -> tuple[str, str]:
    username = os.getenv("FASTWEB_USERNAME", "")
    password = os.getenv("FASTWEB_PASSWORD", "")
    if path:
        try:
            values = json.loads(Path(path).read_text(encoding="utf-8"))
            username, password = values.get("username", ""), values.get("password", "")
        except (json.JSONDecodeError, AttributeError) as error:
            raise FastwebError("invalid credentials file") from error
    if (username or password) and not (
        isinstance(username, str)
        and isinstance(password, str)
        and username
        and password
    ):
        raise FastwebError("missing Fastweb username or password")
    return username, password


def save_cookie(path: str, header: str) -> None:
    target = Path(path)
    # Separate temporary files let manual and scheduled refreshes publish atomically.
    descriptor, name = tempfile.mkstemp(prefix=f".{target.name}-", suffix=".tmp", dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(header + "\n")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def browser_cookie(browser: str, username: str, password: str) -> str:
    """Open a Chromium session and transfer its cookies in memory."""
    script = _API_PATH.parents[2] / "fastweb_browser" / "fastweb_browser_session.mjs"
    try:
        result = subprocess.run(
            ["node", str(script)],
            input=json.dumps({"browser": browser, "username": username, "password": password}),
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise FastwebError("the browser helper requires Node.js 22+ and Chromium") from error
    if result.returncode:
        if result.returncode == BROWSER_CAPTCHA_EXIT:
            raise _API.RecaptchaRequired("MyFastweb requires reCAPTCHA in an interactive browser")
        raise FastwebError("the browser could not establish a MyFastweb session")
    try:
        cookies = json.loads(result.stdout)
        values = {name: value for name, value in cookies if _API._is_auth_cookie(name)}
    except (ValueError, TypeError) as error:
        raise FastwebError("the browser did not return valid MyFastweb cookies") from error
    if not values:
        raise FastwebError("the browser did not return a MyFastweb session cookie")
    return "; ".join(f"{name}={value}" for name, value in values.items())


def read_using_browser(
    browser: str, username: str, password: str, cookie: str, timeout: float
) -> tuple[FastwebClient, dict]:
    """Reuse a working session, or renew it in the browser and verify it."""
    if cookie:
        client = FastwebClient(cookie=cookie)
        try:
            return client, client.get_realtime(timeout)
        except (_API.AuthenticationRequired, _API.InvalidAuth):
            pass
    client = FastwebClient()
    header = browser_cookie(browser, username, password)
    return client, client.verify_browser_session(header, timeout)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cookie-file")
    parser.add_argument("--credentials-file")
    parser.add_argument("--timeout", type=float, default=15)
    parser.add_argument("--browser", help="Chromium/Edge executable for optional session renewal")
    args = parser.parse_args()
    if args.browser and not args.cookie_file:
        parser.error("--browser requires --cookie-file")
    try:
        username, password = read_credentials(args.credentials_file)
        if args.browser and not (username and password):
            raise FastwebError("browser renewal requires Fastweb credentials")
        if args.browser and not Path(args.cookie_file).exists():
            cookie = ""
        else:
            cookie = read_cookie(args.cookie_file)
        if args.browser:
            client, payload = read_using_browser(
                args.browser, username, password, cookie, args.timeout
            )
        else:
            client = FastwebClient(username, password, cookie)
            payload = client.get_realtime(args.timeout)
        if args.cookie_file:
            save_cookie(args.cookie_file, client.cookie_header)
        print(json.dumps(payload, separators=(",", ":")))
        return 0
    except (FastwebError, OSError) as error:
        print(f"fastweb-power-control: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
