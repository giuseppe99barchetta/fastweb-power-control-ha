"""Synchronous client for the private MyFastweb Power Control API."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from http.client import HTTPException, IncompleteRead
from http.cookiejar import Cookie, CookieJar
import json
import logging
import math
from pathlib import Path
import re
from threading import RLock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    Request,
    build_opener,
    urlopen,
)
import uuid

LOGGER = logging.getLogger(__name__)

DASHBOARD_URL = "https://fastweb.it/myfastweb/abbonamento/consumi-power-control/"
AJAX_URL = DASHBOARD_URL + "ajax/"
LED_SETTINGS_URL = (
    "https://fastweb.it/myfastweb/abbonamento/gestione-led-e-avvisi-power-control/"
)
LED_AJAX_URL = LED_SETTINGS_URL + "ajax/"
NOTIFY_SETTINGS_URL = DASHBOARD_URL + "impostazioni/notifiche/"
NOTIFY_AJAX_URL = DASHBOARD_URL + "impostazioni/ajax/"
LOGIN_URL = "https://fastweb.it/myfastweb/accesso/login/"
LOGIN_AJAX_URL = LOGIN_URL + "ajax/"
SET_RM_URL = "https://www.fastweb.it/myfastweb/redirect/set-rm/"
SET_MT_URL = "https://fastweb.it/myfastweb/redirect/set-mt/"
# Portal pages are small; anything bigger is an error page or an attack.
MAX_RESPONSE_BYTES = 5_000_000
# After a rejected login, wait before trying again: polling must not hammer it.
LOGIN_RETRY_SECONDS = 300
# Keep a single retry of a quickly interrupted dashboard read within the poll budget.
DASHBOARD_RETRY_SECONDS = 5
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


def _manifest_version() -> str:
    try:
        manifest = json.loads(
            Path(__file__).with_name("manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return "dev"
    return str(manifest.get("version", "dev"))


USER_AGENT = f"Mozilla/5.0 FastwebPowerControlHA/{_manifest_version()}"
# MyFastweb sets cookies on both hosts; the www handshake may issue host-only ones.
COOKIE_DOMAINS = ("fastweb.it", "www.fastweb.it")
AUTH_COOKIE_NAMES = (
    "FWB_RM",
    "PHPSESSID",
    "fastwebit_cp",
    "FW_TAN",
    "FW_TRK_MYFP_CTYPE",
    "wasin",
)
# Fastweb shards the authenticated session across rotating ``CF<8 hex>`` cookies
# whose names differ per session, so match the pattern instead of fixed names.
_CF_COOKIE = re.compile(r"CF[0-9a-f]{8}\Z")


def _is_auth_cookie(name: str) -> bool:
    return name in AUTH_COOKIE_NAMES or bool(_CF_COOKIE.match(name))
LED_FIELDS = {
    "led_all": "notify_led_all",
    "led_meter": "notify_led_1",
    "led_internet": "notify_led_2",
    "buzzer": "notify_buzz",
}
NOTIFY_BOOL_FIELDS = {
    "power_limit": "contracted_power_limit_exceeded",
    "provider_disconnection": "provider_disconnection",
    "monthly_budget": "monthly_energy_budget",
    "holiday_mode": "holiday_mode",
}
# Fastweb pages sometimes take 30s+, so keep the timeout generous.
REQUEST_TIMEOUT = 60
# The add-on bounds its own browser run at 120 seconds.
BROWSER_ADDON_TIMEOUT = 150
HISTORY_WEEK = "last-seven-days"
HISTORY_MONTH = "last-thirty-days"
NOTIFICATION_FIELDS = ("id", "type", "title", "message", "created_at", "read")
# The portal fills unset holiday dates with these placeholders.
PORTAL_EMPTY_DATES = frozenset({"01/01/2020", "31/12/2020"})


class FastwebError(RuntimeError):
    """A readable Fastweb request error."""


class AuthenticationRequired(FastwebError):
    """The current Fastweb session is not authenticated."""


class InvalidAuth(FastwebError):
    """The supplied credentials cannot establish a Fastweb session."""


class TransientError(FastwebError):
    """Fastweb answered with a temporary failure; credentials are not to blame."""


class SessionNotEstablished(TransientError):
    """Fastweb accepted the login but did not open a portal session."""


class InterruptedRequest(TransientError):
    """The connection closed before Fastweb returned a complete response."""


class RecaptchaRequired(InvalidAuth):
    """Fastweb wants a reCAPTCHA, so only a browser session cookie can help."""


class _TokenParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.token: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "input" and values.get("name") == "securityToken":
            self.token = values.get("value") or self.token


class _FormParser(HTMLParser):
    def __init__(self, form_id: str) -> None:
        super().__init__()
        self.form_id = form_id
        self.in_form = False
        self.fields: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "form" and values.get("id") == self.form_id:
            self.in_form = True
        elif tag == "input" and self.in_form and values.get("name"):
            self.fields[values["name"]] = values.get("value") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self.in_form:
            self.in_form = False


def extract_security_token(page: str) -> str:
    parser = _TokenParser()
    parser.feed(page)
    token = parser.token
    if not token:
        match = re.search(r"securityToken\s*=\s*['\"]([0-9a-fA-F]{64})", page)
        token = match.group(1) if match else None
    if not token:
        raise FastwebError("securityToken not found: the Fastweb page has changed")
    return token


def extract_form_fields(page: str, form_id: str) -> dict[str, str]:
    parser = _FormParser(form_id)
    parser.feed(page)
    if "securityToken" not in parser.fields:
        raise FastwebError(f"unrecognized Fastweb form: {form_id}")
    return parser.fields


def encode_multipart(fields: dict[str, str]) -> tuple[bytes, str]:
    boundary = "----FastwebPowerControl" + uuid.uuid4().hex
    parts: list[str] = []
    for name, value in fields.items():
        parts.extend(
            (f"--{boundary}", f'Content-Disposition: form-data; name="{name}"', "", value)
        )
    parts.extend((f"--{boundary}--", ""))
    return "\r\n".join(parts).encode(), f"multipart/form-data; boundary={boundary}"


def parse_cookie_header(header: str) -> dict[str, str]:
    header = header.strip()
    if _CONTROL_CHARACTERS.search(header):
        raise InvalidAuth("the session cookie contains invalid characters")
    cookies: dict[str, str] = {}
    header = re.sub(r"^(?:set-)?cookie\s*:\s*", "", header, flags=re.IGNORECASE)
    # Accepts ``name=value``, Firefox's ``name:"value"``, optional quotes, and a
    # lone value (taken as the long-lived FWB_RM token).
    for part in header.split(";"):
        match = re.match(r"([\w.-]+)\s*[=:]\s*(.*)", part.strip(), re.DOTALL)
        if match:
            cookies[match[1]] = match[2].strip().strip("\"'")
    if len(header) >= 40 and ";" not in header and not cookies.keys() & set(AUTH_COOKIE_NAMES):
        return {"FWB_RM": header.strip("\"'")}
    return cookies


def _portal_date(value: date | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, date):
        return value.strftime("%d/%m/%Y")
    try:
        return date.fromisoformat(value).strftime("%d/%m/%Y")
    except ValueError as error:
        raise FastwebError("invalid holiday date") from error


def _iso_date(value: str) -> str | None:
    if not value or value in PORTAL_EMPTY_DATES:
        return None
    try:
        return datetime.strptime(value, "%d/%m/%Y").date().isoformat()
    except ValueError as error:
        raise FastwebError("invalid holiday date returned by Fastweb") from error


def _is_fastweb_url(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme == "https" and (host == "fastweb.it" or host.endswith(".fastweb.it"))


def _is_login_url(url: str) -> bool:
    """Return whether the portal sent us to its sign-in pages."""
    return "/accesso/" in url or "/contenuti-riservati/" in url


def _on_portal_host(url: str, host: str) -> str:
    return urlsplit(url)._replace(netloc=host).geturl()


class _FastwebRedirectHandler(HTTPRedirectHandler):
    """Never follow a redirect that leaves fastweb.it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_fastweb_url(newurl):
            raise HTTPError(req.full_url, code, "redirect outside fastweb.it", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_text(response) -> str:
    """Read a bounded response body, tolerating unknown charsets and bad bytes."""
    try:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    except (ConnectionError, IncompleteRead) as error:
        raise InterruptedRequest(f"Fastweb response failed: {type(error).__name__}") from error
    except (OSError, HTTPException) as error:
        raise TransientError(f"Fastweb response failed: {type(error).__name__}") from error
    if len(raw) > MAX_RESPONSE_BYTES:
        raise FastwebError("Fastweb response is too large")
    try:
        return raw.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _threshold(value: object) -> float:
    try:
        number = float(str(value or 0).replace(",", "."))
    except ValueError as error:
        raise FastwebError("invalid monthly threshold returned by Fastweb") from error
    if not math.isfinite(number):
        raise FastwebError("invalid monthly threshold returned by Fastweb")
    return number


def _parse_latest(data: dict) -> list[dict]:
    latest = data.get("latest")
    if not isinstance(latest, dict):
        raise FastwebError("invalid Fastweb recent consumption response")
    samples: dict[datetime, tuple[str, float]] = {}
    for fallback_time, sample in latest.items():
        if not isinstance(sample, dict):
            continue
        timestamp = sample.get("time") or fallback_time
        power = sample.get("power")
        if not isinstance(timestamp, str) or not isinstance(power, (int, float)):
            continue
        try:
            normalized = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        # Order by instant, not text: offsets differ across a DST change.
        instant = normalized if normalized.tzinfo else normalized.replace(tzinfo=UTC)
        samples[instant] = (normalized.isoformat(), max(0.0, float(power)))
    if not samples:
        raise FastwebError("Fastweb returned no recent consumption samples")
    return [{"time": samples[key][0], "power": samples[key][1]} for key in sorted(samples)]


def _parse_notifications(items: object) -> list[dict]:
    """Keep the portal notification fields, oldest first; skip malformed items."""
    if not isinstance(items, list):
        return []
    notifications = [
        {key: item.get(key) for key in NOTIFICATION_FIELDS}
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and isinstance(item.get("created_at"), str)
    ]
    return sorted(notifications, key=lambda item: item["created_at"])


def _frame_rows(frame: object) -> list[dict[str, float]]:
    """Turn a pandas-style ``{index, columns, data}`` frame into one dict per row."""
    if not isinstance(frame, dict):
        raise FastwebError("invalid Fastweb consumption history response")
    columns, rows = frame.get("columns"), frame.get("data")
    if not isinstance(columns, list) or not isinstance(rows, list):
        raise FastwebError("invalid Fastweb consumption history response")
    return [
        {
            str(column): max(0.0, float(value)) / 1000
            for column, value in zip(columns, row, strict=False)
            if isinstance(value, (int, float))
        }
        for row in rows
        if isinstance(row, list)
    ]


def _parse_history(data: dict) -> dict:
    """Normalize ``consumptionOwnMedium`` (values in Wh) to kWh."""
    medium = data.get("medium_o")
    totals = data.get("totals")
    if not isinstance(medium, dict) or not isinstance(totals, dict):
        raise FastwebError("invalid Fastweb consumption history response")
    total = medium.get("total_consumption") or {}
    categories = _frame_rows(medium.get("electricity_data"))
    breakdown = (medium.get("daily_breakdown") or {}).get("selected_period")
    daily_categories = _frame_rows(breakdown) if breakdown else []
    period = totals.get("period")
    if isinstance(period, list):
        days = [
            {"day": item["day"], "energy": max(0.0, float(item["total"])) / 1000}
            for item in period
            if isinstance(item, dict)
            and isinstance(item.get("day"), str)
            and isinstance(item.get("total"), (int, float))
        ]
    else:
        # Thirty-day responses total by week; daily values come from the breakdown.
        index = breakdown.get("index") if isinstance(breakdown, dict) else None
        days = [
            {"day": str(day)[:10], "energy": sum(row.values())}
            for day, row in zip(index or [], daily_categories, strict=False)
        ]
    if not days or not isinstance(total.get("selected_period"), (int, float)):
        raise FastwebError("Fastweb returned no consumption history")
    previous = total.get("previous_period")
    return {
        "period_energy": max(0.0, float(total["selected_period"])) / 1000,
        "previous_period_energy": (
            max(0.0, float(previous)) / 1000 if isinstance(previous, (int, float)) else None
        ),
        "days": days,
        "categories": categories[0] if categories else {},
        "last_day_categories": daily_categories[-1] if daily_categories else {},
    }


def _make_cookie(name: str, value: str) -> Cookie:
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain="fastweb.it",
        domain_specified=False,
        domain_initial_dot=False,
        path="/",
        path_specified=True,
        secure=True,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
    )


class FastwebClient:
    """Keep one authenticated, thread-safe Fastweb session."""

    def __init__(
        self,
        username: str = "",
        password: str = "",
        cookie: str = "",
        *,
        browser_cookie_file: Path | None = None,
    ) -> None:
        self.username = username
        self.password = password
        self.jar = CookieJar()
        self._lock = RLock()
        self._token: str | None = None
        self._dashboard_url = DASHBOARD_URL
        self._login_retry_at = 0.0
        self._has_read_realtime = False
        self._login_rejected = False
        self._browser_cookie_file = browser_cookie_file
        self._browser_cookie_seen = cookie
        # ``build_opener`` creates an SSL context and loads system certificates.
        # Keep that blocking work out of Home Assistant's event loop; callers
        # invoke the synchronous request methods in the executor.
        self._opener = None
        self._add_cookies(parse_cookie_header(cookie))

    @contextmanager
    def _fresh_jar(self):
        """Empty the cookie jar; put the old cookies back if a Fastweb error escapes."""
        previous = list(self.jar)
        self.jar.clear()
        try:
            yield
        except FastwebError:
            self.jar.clear()  # drop partial cookies from the failed attempt
            for cookie in previous:
                self.jar.set_cookie(cookie)
            raise

    def _add_cookies(self, cookies: dict[str, str]) -> None:
        for name, value in cookies.items():
            if _is_auth_cookie(name):
                self.jar.set_cookie(_make_cookie(name, value))

    @property
    def cookie_header(self) -> str:
        with self._lock:
            cookies = {
                cookie.name: cookie.value
                for cookie in self.jar
                if cookie.domain.lstrip(".") in COOKIE_DOMAINS
                and _is_auth_cookie(cookie.name)
                and not cookie.is_expired()
            }
            # Fixed names first in their known order, then the rotating CF cookies.
            ordered = [name for name in AUTH_COOKIE_NAMES if name in cookies]
            ordered += sorted(name for name in cookies if name not in AUTH_COOKIE_NAMES)
            return "; ".join(f"{name}={cookies[name]}" for name in ordered)

    def _open(self, request: Request, timeout: float):
        if self._opener is None:
            self._opener = build_opener(_FastwebRedirectHandler(), HTTPCookieProcessor(self.jar))
        started = monotonic()
        try:
            response = self._opener.open(request, timeout=timeout)
            LOGGER.debug(
                "Fastweb HTTP %s %s %s completed in %.2fs (status %s)",
                request.get_method(),
                urlsplit(request.full_url).hostname,
                urlsplit(request.full_url).path,
                monotonic() - started,
                response.status,
            )
            return response
        except HTTPError as error:
            LOGGER.warning(
                "Fastweb HTTP %s %s %s returned %s after %.2fs",
                request.get_method(),
                urlsplit(request.full_url).hostname,
                urlsplit(request.full_url).path,
                error.code,
                monotonic() - started,
            )
            if error.code in {401, 403}:
                raise AuthenticationRequired("Fastweb session expired") from error
            if error.code == 429 or 500 <= error.code < 600:
                raise TransientError(f"Fastweb returned HTTP {error.code}") from error
            if error.code in {301, 302, 303, 307, 308}:
                location = error.headers.get("Location", "")
                source = urlsplit(error.geturl()).path
                destination = urlsplit(urljoin(error.geturl(), location)).path if location else ""
                if _is_login_url(source) or _is_login_url(destination):
                    raise AuthenticationRequired("Fastweb redirected to login") from error
                original = urlsplit(request.full_url).path
                raise FastwebError(
                    f"Fastweb returned HTTP {error.code} while requesting "
                    f"{request.get_method()} {original} (redirect {source} to {destination})"
                ) from error
            raise FastwebError(f"Fastweb returned HTTP {error.code}") from error
        except URLError as error:
            interrupted = isinstance(error.reason, (ConnectionError, IncompleteRead))
            log = LOGGER.debug if interrupted else LOGGER.warning
            log(
                "Fastweb HTTP %s %s %s failed after %.2fs (%s)",
                request.get_method(),
                urlsplit(request.full_url).hostname,
                urlsplit(request.full_url).path,
                monotonic() - started,
                type(error.reason).__name__,
            )
            if interrupted:
                raise InterruptedRequest(
                    f"Fastweb connection failed: {type(error.reason).__name__}"
                ) from error
            raise TransientError(
                f"Fastweb connection failed: {type(error.reason).__name__}"
            ) from error
        except (OSError, HTTPException, ValueError) as error:
            # Timeouts and dropped connections surface here, after the request left.
            interrupted = isinstance(error, (ConnectionError, IncompleteRead))
            log = LOGGER.debug if interrupted else LOGGER.warning
            log(
                "Fastweb HTTP %s %s failed after %.2fs (%s)",
                request.get_method(),
                urlsplit(request.full_url).path,
                monotonic() - started,
                type(error).__name__,
            )
            message = f"Fastweb connection failed: {type(error).__name__}"
            if interrupted:
                raise InterruptedRequest(message) from error
            if isinstance(error, ValueError):
                raise FastwebError(message) from error
            raise TransientError(message) from error

    def _load_page(self, url: str, timeout: float) -> tuple[str, str]:
        with self._open(Request(url, headers={"User-Agent": USER_AGENT}), timeout) as response:
            final_url = response.geturl()
            page = _read_text(response)
        host = urlsplit(final_url).hostname
        if _is_login_url(final_url):
            LOGGER.debug("Fastweb portal page %s returned to login on %s", urlsplit(url).path, host)
            raise AuthenticationRequired("Fastweb session expired")
        if host is None or host not in COOKIE_DOMAINS:
            raise FastwebError("Fastweb portal redirected to an unexpected host")
        portal_url = _on_portal_host(url, host)
        LOGGER.debug("Fastweb portal page %s served by %s", urlsplit(url).path, host)
        return page, portal_url

    def _load_portal_page(self, url: str, timeout: float) -> tuple[str, str]:
        try:
            return self._load_page(url, timeout)
        except AuthenticationRequired:
            # A session issued on one host may still be valid on the other.
            host = urlsplit(url).hostname
            alternate = "fastweb.it" if host == "www.fastweb.it" else "www.fastweb.it"
            return self._load_page(_on_portal_host(url, alternate), timeout)

    def _authenticated_page(self, url: str, timeout: float) -> tuple[str, str]:
        try:
            if self.cookie_header:
                return self._load_portal_page(url, timeout)
            return self._load_page(url, timeout)
        except AuthenticationRequired:
            self._token = None
            browser_page = self._load_browser_session(url, timeout)
            if browser_page is not None:
                return browser_page
            # Stale portal cookies can override the session established by a
            # successful login and trigger an endless /accesso/ redirect.
            # Start reauthentication with a fresh cookie jar; the opener keeps
            # using this same jar and collects the new Set-Cookie headers.
            # A blocked login (reCAPTCHA, outage) must not cost the pasted cookie.
            with self._fresh_jar():
                self._login(timeout)
            try:
                return self._load_portal_page(url, timeout)
            except AuthenticationRequired as error:
                self._login_retry_at = monotonic() + LOGIN_RETRY_SECONDS
                raise SessionNotEstablished(
                    "Fastweb did not establish an authenticated session"
                ) from error
            except TransientError:
                self._login_retry_at = monotonic() + LOGIN_RETRY_SECONDS
                raise

    def _load_browser_session(self, url: str, timeout: float) -> tuple[str, str] | None:
        """Try a new session supplied by the optional browser helper."""
        if self._browser_cookie_file is None:
            return None
        try:
            with self._browser_cookie_file.open(encoding="utf-8") as file:
                header = file.read(32769).strip()
            if not header or header == self._browser_cookie_seen or len(header) > 32768:
                return None
            cookies = parse_cookie_header(header)
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError, InvalidAuth):
            LOGGER.warning("Could not read the Fastweb browser session file")
            return None
        if not any(_is_auth_cookie(name) for name in cookies):
            return None

        try:
            with self._fresh_jar():
                self._add_cookies(cookies)
                page = self._load_portal_page(url, timeout)
        except AuthenticationRequired:
            self._browser_cookie_seen = header
            return None
        self._browser_cookie_seen = header
        self._login_retry_at = 0.0
        return page

    def _login(self, timeout: float) -> None:
        if monotonic() < self._login_retry_at:
            raise TransientError("Fastweb login paused after a recent failure")
        try:
            self._login_request(timeout)
        except RecaptchaRequired:
            raise
        except InvalidAuth as error:
            if not self._has_read_realtime or self._login_rejected:
                raise
            self._login_rejected = True
            self._login_retry_at = monotonic() + LOGIN_RETRY_SECONDS
            raise TransientError(f"Fastweb login rejected; will retry: {error}") from error
        except TransientError:
            self._login_retry_at = monotonic() + LOGIN_RETRY_SECONDS
            raise
        self._login_rejected = False

    def _login_request(self, timeout: float) -> None:
        if not self.username or not self.password:
            raise InvalidAuth("missing Fastweb credentials")

        try:
            with self._open(
                Request(LOGIN_URL, headers={"User-Agent": USER_AGENT}), timeout
            ) as response:
                page = _read_text(response)
        except AuthenticationRequired as error:
            raise TransientError("Fastweb rejected the login page request") from error
        try:
            fields = extract_form_fields(page, "formLogin")
        except FastwebError as error:
            raise TransientError("Fastweb login form unavailable") from error
        fields.update(
            {
                "username": self.username,
                "password": self.password,
                # The standard session skips the separate remember-me handoff.
                "PersistentLogin": "",
                "g-recaptcha-response-unified": "",
            }
        )
        request = Request(
            LOGIN_AJAX_URL,
            data=urlencode(fields).encode(),
            method="POST",
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://fastweb.it",
                "Referer": LOGIN_URL,
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        try:
            with self._open(request, timeout) as response:
                raw = _read_text(response)
        except AuthenticationRequired as error:
            raise TransientError("Fastweb rejected the login request") from error
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as error:
            raise TransientError("unexpected Fastweb login response") from error
        if not isinstance(payload, dict):
            raise TransientError("unexpected Fastweb login response")
        code = payload.get("errorCode")
        if code != 0 and payload.get("needRecaptcha"):
            # ponytail: CAPTCHA bypass is not a valid automation path.
            raise RecaptchaRequired("Fastweb requires reCAPTCHA; automatic login stopped")
        if type(code) is not int:
            raise TransientError("unexpected Fastweb login response")
        if code != 0:
            message = _CONTROL_CHARACTERS.sub(" ", str(payload.get("errorMessage") or ""))
            raise InvalidAuth(message[:200] or "Fastweb login failed")

        LOGGER.debug("Fastweb login endpoint accepted the credentials")
        for enabled, url in ((payload.get("rm"), SET_RM_URL), (payload.get("mt"), SET_MT_URL)):
            if enabled:
                try:
                    with self._open(
                        Request(
                            url,
                            headers={"User-Agent": USER_AGENT, "Referer": LOGIN_URL},
                        ),
                        timeout,
                    ) as response:
                        _read_text(response)
                except AuthenticationRequired as error:
                    raise TransientError("Fastweb rejected a post-login redirect") from error
        if payload.get("redirectURI"):
            url = urljoin(LOGIN_URL, str(payload["redirectURI"]))
            if not _is_fastweb_url(url):
                raise FastwebError("Fastweb sent a login redirect outside fastweb.it")
            try:
                with self._open(
                    Request(
                        url,
                        headers={"User-Agent": USER_AGENT, "Referer": LOGIN_URL},
                    ),
                    timeout,
                ) as response:
                    _read_text(response)
            except AuthenticationRequired as error:
                raise TransientError("Fastweb rejected the post-login redirect") from error

    def _post_json(
        self, url: str, referer: str, fields: dict[str, str], timeout: float
    ) -> dict:
        body, content_type = encode_multipart(fields)
        request = Request(
            url,
            data=body,
            method="POST",
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Content-Type": content_type,
                "Referer": referer,
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        with self._open(request, timeout) as response:
            final_url = response.geturl()
            raw = _read_text(response)
        if _is_login_url(final_url):
            raise AuthenticationRequired("Fastweb session expired while writing data")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as error:
            raise FastwebError("unexpected Fastweb response") from error
        if not isinstance(payload, dict):
            raise FastwebError("unexpected Fastweb response")
        if payload.get("errorCode") != 0:
            message = _CONTROL_CHARACTERS.sub(" ", str(payload.get("errorMessage") or ""))
            raise FastwebError(message[:200] or "Fastweb rejected the request")
        return payload

    def _submit_form(
        self, page_url: str, ajax_url: str, fields: dict[str, str], timeout: float
    ) -> dict:
        """Post a settings form, reloading the page token once if the session expired."""
        try:
            return self._post_json(
                _on_portal_host(ajax_url, urlsplit(page_url).netloc), page_url, fields, timeout
            )
        except AuthenticationRequired:
            form, page_url = self._form(page_url, timeout)
            fields["securityToken"] = form["securityToken"]
            return self._post_json(
                _on_portal_host(ajax_url, urlsplit(page_url).netloc), page_url, fields, timeout
            )

    def _dashboard_action(
        self, action: str, extra: dict[str, str] | None = None, timeout: float = REQUEST_TIMEOUT
    ) -> dict:
        """Call a read-only dashboard action with bounded recovery."""
        renewed = False
        retried = False
        read_timeout = timeout
        while True:
            if self._token is None:
                page, self._dashboard_url = self._authenticated_page(self._dashboard_url, timeout)
                self._token = extract_security_token(page)
            fields = {"securityToken": self._token, "action": action, **(extra or {})}
            ajax_url = _on_portal_host(AJAX_URL, urlsplit(self._dashboard_url).netloc)
            started = monotonic()
            try:
                return self._post_json(ajax_url, self._dashboard_url, fields, read_timeout)
            except AuthenticationRequired:
                self._token = None
                if renewed:
                    raise
                renewed = True
            except InterruptedRequest:
                if retried or monotonic() - started >= DASHBOARD_RETRY_SECONDS:
                    raise
                retried = True
                read_timeout = min(timeout, DASHBOARD_RETRY_SECONDS)

    def _form(self, url: str, timeout: float) -> tuple[dict[str, str], str]:
        page, page_url = self._authenticated_page(url, timeout)
        return extract_form_fields(page, "request_form"), page_url

    @staticmethod
    def _validate_realtime(payload: dict) -> dict:
        try:
            realtime = payload["data"]["realtime"]
        except (KeyError, TypeError) as error:
            raise FastwebError("unexpected Fastweb realtime response") from error
        if (
            isinstance(realtime, bool)
            or not isinstance(realtime, (int, float))
            or not math.isfinite(realtime)
            or realtime < 0
        ):
            raise FastwebError("invalid Fastweb realtime response")
        payload["data"].pop("realtime_sin", None)
        return payload

    def verify_browser_session(self, header: str, timeout: float = REQUEST_TIMEOUT) -> dict:
        """Verify and install a browser session without falling back to native login."""
        with self._lock:
            try:
                with self._fresh_jar():
                    self._add_cookies(parse_cookie_header(header))
                    page, page_url = self._load_portal_page(DASHBOARD_URL, timeout)
                    token = extract_security_token(page)
                    ajax_url = _on_portal_host(AJAX_URL, urlsplit(page_url).netloc)
                    payload = self._validate_realtime(self._post_json(
                        ajax_url,
                        page_url,
                        {"action": "consumptionRealtime", "securityToken": token},
                        timeout,
                    ))
            except FastwebError as error:
                raise TransientError("Fastweb browser session failed verification") from error
            self._token = token
            self._dashboard_url = page_url
            self._login_retry_at = 0.0
            self._has_read_realtime = True
            self._login_rejected = False
            return payload

    def renew_with_browser(self, url: str) -> dict:
        """Get a session from the Fastweb Browser add-on and adopt it once verified."""
        # Runs outside the client lock: the add-on can take a minute or more.
        body = json.dumps({"username": self.username, "password": self.password}).encode()
        request = Request(
            f"{url}/session", data=body, headers={"Content-Type": "application/json"}
        )
        try:
            with urlopen(request, timeout=BROWSER_ADDON_TIMEOUT) as response:  # noqa: S310
                result = json.loads(response.read(MAX_RESPONSE_BYTES))
        except (OSError, ValueError) as error:
            raise TransientError("the Fastweb browser add-on is unavailable") from error
        status = result.get("status") if isinstance(result, dict) else None
        if status == "recaptcha":
            raise RecaptchaRequired("Fastweb requires reCAPTCHA in an interactive browser")
        cookie = result.get("cookie") if status == "ok" else None
        if not isinstance(cookie, str) or not cookie:
            raise TransientError("the Fastweb browser add-on could not sign in")
        return self.verify_browser_session(cookie)

    def get_realtime(self, timeout: float = REQUEST_TIMEOUT) -> dict:
        """Return realtime consumption, reusing the page token while valid."""
        with self._lock:
            payload = self._validate_realtime(
                self._dashboard_action("consumptionRealtime", timeout=timeout)
            )
            self._has_read_realtime = True
            self._login_rejected = False
            return payload

    def get_status(self, timeout: float = REQUEST_TIMEOUT) -> dict:
        """Return plug connectivity and unread portal notifications."""
        with self._lock:
            status_data = self._dashboard_action("plugStatus", timeout=timeout).get("data")
            notify_data = self._dashboard_action(
                "loadNotify", {"notificationId": ""}, timeout
            ).get("data")
            if not isinstance(status_data, dict) or not isinstance(notify_data, dict):
                raise FastwebError("invalid Fastweb status response")
            status = status_data.get("status")
            unread = notify_data.get("unread")
            if not isinstance(status, str) or not isinstance(unread, int):
                raise FastwebError("invalid Fastweb status response")
            return {
                "plug_status": status,
                "plug_online": status.upper() == "ONLINE",
                "notifications_unread": max(0, unread),
                "notifications": _parse_notifications(notify_data.get("notifications")),
            }

    def get_latest(self, timeout: float = REQUEST_TIMEOUT) -> list[dict]:
        """Return recent power samples used to backfill cumulative energy."""
        with self._lock:
            payload = self._dashboard_action("consumptionLatest", timeout=timeout)
            return _parse_latest(payload.get("data") or {})

    def _history(self, period: str, timeout: float) -> dict:
        payload = self._dashboard_action(
            "consumptionOwnMedium", {"period": period, "includePrevious": "1"}, timeout
        )
        return _parse_history(payload.get("data") or {})

    def get_history(self, timeout: float = REQUEST_TIMEOUT) -> dict:
        """Return the last seven days, with the last thirty under ``month``."""
        with self._lock:
            history = self._history(HISTORY_WEEK, timeout)
            try:
                history["month"] = self._history(HISTORY_MONTH, timeout)
            except InvalidAuth:
                raise
            except FastwebError as error:
                # The weekly data is still useful when the monthly view fails.
                LOGGER.debug("Fastweb monthly history unavailable: %s", error)
                history["month"] = None
            return history

    def _led_settings(self, fields: dict[str, str]) -> dict[str, bool]:
        if not any(field in fields for field in LED_FIELDS.values()):
            raise FastwebError("unrecognized Fastweb LED settings form")
        return {key: fields.get(field) == "Y" for key, field in LED_FIELDS.items()}

    def _notification_settings(self, fields: dict[str, str]) -> dict:
        if not any(field in fields for field in NOTIFY_BOOL_FIELDS.values()):
            raise FastwebError("unrecognized Fastweb notification settings form")
        return {
            **{
                key: fields.get(field) == "Y"
                for key, field in NOTIFY_BOOL_FIELDS.items()
            },
            "monthly_threshold": _threshold(fields.get("monthly_energy_threshold")),
            "holiday_from": _iso_date(fields.get("holiday_mode_from", "")),
            "holiday_to": _iso_date(fields.get("holiday_mode_to", "")),
        }

    def get_settings(self, timeout: float = REQUEST_TIMEOUT) -> dict:
        """Read all settings exposed by the Fastweb portal."""
        with self._lock:
            led, _ = self._form(LED_SETTINGS_URL, timeout)
            notifications, _ = self._form(NOTIFY_SETTINGS_URL, timeout)
            return {
                "led": self._led_settings(led),
                "notifications": self._notification_settings(notifications),
            }

    def update_led_settings(self, changes: dict, timeout: float = REQUEST_TIMEOUT) -> dict:
        """Update LED/buzzer values while preserving the other portal settings."""
        with self._lock:
            form, page_url = self._form(LED_SETTINGS_URL, timeout)
            current = self._led_settings(form)
            for key, value in changes.items():
                if key not in LED_FIELDS or not isinstance(value, bool):
                    raise FastwebError(f"invalid LED setting: {key}")
                current[key] = value
            if "led_all" in changes:
                current["led_meter"] = current["led_all"]
                current["led_internet"] = current["led_all"]
            elif "led_meter" in changes or "led_internet" in changes:
                current["led_all"] = current["led_meter"] and current["led_internet"]

            fields = {"securityToken": form["securityToken"], "action": "settings_led"}
            fields.update(
                {field: "Y" if current[key] else "N" for key, field in LED_FIELDS.items()}
            )
            self._submit_form(page_url, LED_AJAX_URL, fields, timeout)
            return current

    def update_notification_settings(self, changes: dict, timeout: float = REQUEST_TIMEOUT) -> dict:
        """Update notification values while preserving the rest of the form."""
        with self._lock:
            form, page_url = self._form(NOTIFY_SETTINGS_URL, timeout)
            current = self._notification_settings(form)
            for key, value in changes.items():
                if key in NOTIFY_BOOL_FIELDS and isinstance(value, bool):
                    current[key] = value
                elif key == "monthly_threshold" and isinstance(value, (int, float)):
                    if value <= 0:
                        raise FastwebError("monthly threshold must be greater than zero")
                    current[key] = value
                elif key in {"holiday_from", "holiday_to"}:
                    current[key] = value.isoformat() if isinstance(value, date) else value
                    _portal_date(current[key])
                else:
                    raise FastwebError(f"invalid notification setting: {key}")

            # Turning the warning off clears the range, unless the caller sets one.
            if changes.get("holiday_mode") is False and not changes.keys() & {
                "holiday_from",
                "holiday_to",
            }:
                current["holiday_from"] = current["holiday_to"] = None
            if current["monthly_budget"] and current["monthly_threshold"] <= 0:
                raise FastwebError("monthly threshold must be greater than zero")
            if current["holiday_mode"]:
                start = current["holiday_from"]
                end = current["holiday_to"]
                if not start or not end or date.fromisoformat(start) > date.fromisoformat(end):
                    raise FastwebError(
                        "set a valid holiday date range before enabling holiday mode"
                    )

            enabled = [current[key] for key in NOTIFY_BOOL_FIELDS]
            fields = {
                "securityToken": form["securityToken"],
                "action": "settings_notify",
                "all": "Y" if all(enabled) else "N",
                **{
                    field: "Y" if current[key] else "N"
                    for key, field in NOTIFY_BOOL_FIELDS.items()
                },
                "monthly_energy_threshold": f"{current['monthly_threshold']:g}",
                "holiday_mode_from": _portal_date(current["holiday_from"]),
                "holiday_mode_to": _portal_date(current["holiday_to"]),
            }
            self._submit_form(page_url, NOTIFY_AJAX_URL, fields, timeout)
            return current

