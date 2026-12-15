"""Tests for the synchronous MyFastweb client."""

from __future__ import annotations

from datetime import date
import http.client
from http.cookiejar import Cookie
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import parse_qs
from urllib.request import Request

import pytest

from custom_components.fastweb_power_control import api
from custom_components.fastweb_power_control.api import (
    DASHBOARD_URL,
    AuthenticationRequired,
    FastwebClient,
    FastwebError,
    InterruptedRequest,
    InvalidAuth,
    RecaptchaRequired,
    TransientError,
    _iso_date,
    _make_cookie,
    _parse_history,
    _parse_latest,
    _parse_notifications,
    _portal_date,
    encode_multipart,
    extract_form_fields,
    extract_security_token,
    parse_cookie_header,
)
from custom_components.fastweb_power_control.const import trapezoid_kwh

TOKEN = "a" * 64


def _host_cookie(name: str, value: str, domain: str) -> Cookie:
    """A cookie as http.cookiejar stores it after a Set-Cookie without Domain."""
    cookie = _make_cookie(name, value)
    cookie.domain = domain
    return cookie


def test_security_token_from_input_and_script() -> None:
    assert extract_security_token(f'<input value="{TOKEN}" name="securityToken">') == TOKEN
    assert extract_security_token(f'<script>securityToken="{TOKEN}";</script>') == TOKEN
    with pytest.raises(FastwebError):
        extract_security_token("<html></html>")


def test_form_fields() -> None:
    fields = extract_form_fields(
        f'<form id="request_form"><input name="securityToken" value="{TOKEN}">'
        '<input name="notify_led_all" value="Y"></form><input name="outside">',
        "request_form",
    )
    assert fields == {"securityToken": TOKEN, "notify_led_all": "Y"}
    with pytest.raises(FastwebError):
        extract_form_fields("<form id='other'></form>", "request_form")


def test_multipart_and_cookie_header() -> None:
    body, content_type = encode_multipart({"action": "consumptionRealtime"})
    assert b"consumptionRealtime" in body and "boundary=" in content_type
    assert parse_cookie_header("a=1; b=2") == {"a": "1", "b": "2"}
    assert parse_cookie_header("Cookie: a=1; b=2") == {"a": "1", "b": "2"}


def test_dates() -> None:
    assert _portal_date("2026-07-13") == "13/07/2026"
    assert _portal_date(None) == ""
    assert _iso_date("13/07/2026") == "2026-07-13"
    assert _iso_date("01/01/2020") is None
    with pytest.raises(FastwebError):
        _portal_date("13/07/2026")


def test_latest_samples_sorted_and_cleaned() -> None:
    latest = _parse_latest(
        {
            "latest": {
                "2026-07-13T10:01:00+02:00": {"power": 200},
                "2026-07-13T10:00:00+02:00": {"power": -5},
                "broken": {"power": "x"},
            }
        }
    )
    assert [sample["power"] for sample in latest] == [0.0, 200.0]
    with pytest.raises(FastwebError):
        _parse_latest({"latest": {}})


def test_notifications_parsed_oldest_first() -> None:
    items = [
        {"id": "b", "type": "provider_disconnection", "title": "T", "message": "M",
         "created_at": "2026-08-17T16:49:54Z", "read": True, "extra": "dropped"},
        {"id": "a", "type": "contracted_power_limit_exceeded", "title": "T", "message": "M",
         "created_at": "2026-07-26T05:06:49Z", "read": False},
        {"id": 3, "created_at": "2026-01-01T00:00:00Z"},
        "broken",
    ]
    parsed = _parse_notifications(items)
    assert [item["id"] for item in parsed] == ["a", "b"]
    assert "extra" not in parsed[1]
    assert _parse_notifications(None) == []


HISTORY_RESPONSE = {
    "medium_o": {
        "account_number": "000",
        "period": "last-seven-days",
        "electricity_data": {
            "index": [0],
            "columns": ["fridge", "washing_machine", "standby"],
            "data": [[1500.0, 2250.0, 7000.0]],
        },
        "total_consumption": {"selected_period": 21000.0, "previous_period": 18500.0},
        "daily_breakdown": {
            "selected_period": {
                "index": ["2026-10-17T00:00:00", "2026-10-18T00:00:00"],
                "columns": ["standby", "fridge", "washing_machine"],
                "data": [[4000.0, 900.0, 450.0], [5000.0, 600.0, 1800.0]],
            }
        },
    },
    "totals": {
        "period": [
            {"label": "17/10", "total": 9000.0, "day": "2026-10-17"},
            {"label": "18/10", "total": 12000.0, "day": "2026-10-18"},
        ],
        "previous": [{"label": "10/10", "total": 9000.0}],
    },
    "type": "day",
}


def test_history_converted_to_kwh() -> None:
    history = _parse_history(HISTORY_RESPONSE)
    assert history["period_energy"] == 21.0
    assert history["previous_period_energy"] == 18.5
    assert history["days"][-1] == {"day": "2026-10-18", "energy": 12.0}
    assert history["categories"] == {"fridge": 1.5, "washing_machine": 2.25, "standby": 7.0}
    # Columns are matched by name: their order differs between the two frames.
    assert history["last_day_categories"] == {
        "standby": 5.0,
        "fridge": 0.6,
        "washing_machine": 1.8,
    }
    assert "account_number" not in str(history)
    with pytest.raises(FastwebError):
        _parse_history({"medium_o": {}, "totals": {"period": []}})
    with pytest.raises(FastwebError):
        _parse_history({})


def test_thirty_day_history_uses_daily_breakdown() -> None:
    month = {
        "medium_o": {
            **HISTORY_RESPONSE["medium_o"],
            "period": "last-thirty-days",
            "total_consumption": {"selected_period": 380000.0, "previous_period": 510000.0},
        },
        # Thirty-day totals are weekly and keyed by week start.
        "totals": {"period": {"2026-10-12": {"total": 21000.0, "start": "2026-10-12"}}},
        "type": "month",
    }
    history = _parse_history(month)
    assert history["period_energy"] == 380.0
    assert history["days"] == [
        {"day": "2026-10-17", "energy": pytest.approx(5.35)},
        {"day": "2026-10-18", "energy": pytest.approx(7.4)},
    ]


def test_monthly_history_failure_keeps_weekly(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FastwebClient()
    calls: list[str] = []

    def fake_history(period: str, timeout: float) -> dict:
        calls.append(period)
        if period == "last-thirty-days":
            raise FastwebError("monthly view down")
        return {"period_energy": 1.0}

    monkeypatch.setattr(client, "_history", fake_history)
    assert client.get_history() == {"period_energy": 1.0, "month": None}
    assert calls == ["last-seven-days", "last-thirty-days"]


def test_trapezoid() -> None:
    assert trapezoid_kwh(1000, 1000, 3600) == 1
    assert trapezoid_kwh(-100, -100, 3600) == 0


def test_cookie_header_keeps_www_cookies() -> None:
    """Cookies issued host-only by www.fastweb.it must be persisted too."""
    client = FastwebClient()
    client.jar.set_cookie(_host_cookie("FWB_RM", "remember", "www.fastweb.it"))
    client.jar.set_cookie(_host_cookie("PHPSESSID", "session", ".fastweb.it"))
    client.jar.set_cookie(_host_cookie("FWB_RM", "foreign", "example.com"))
    client.jar.set_cookie(_host_cookie("tracking", "ignored", "fastweb.it"))
    assert client.cookie_header == "FWB_RM=remember; PHPSESSID=session"


def test_rotating_cf_session_cookies_are_kept() -> None:
    """The authenticated session rides on rotating CF<hex> cookies, not a fixed pair."""
    client = FastwebClient(cookie="FWB_RM=rm; CF2fe8fec1=a; CF2f948afd=b; _ga=track")
    assert client.cookie_header == "FWB_RM=rm; CF2f948afd=b; CF2fe8fec1=a"


def test_restored_cookies_are_sent_to_both_hosts() -> None:
    client = FastwebClient(cookie="FWB_RM=abc; unknown=1")
    for url in (DASHBOARD_URL, DASHBOARD_URL.replace("://", "://www.")):
        request = Request(url)
        client.jar.add_cookie_header(request)
        assert request.get_header("Cookie") == "FWB_RM=abc"


def test_expired_cookie_does_not_poison_login() -> None:
    client = FastwebClient("user", "password", "FWB_RM=old; PHPSESSID=old")
    visited: list[str] = []

    def fake_page(url: str, timeout: float) -> tuple[str, str]:
        visited.append(url)
        if len(visited) < 4:
            raise AuthenticationRequired("session expired")
        return "authenticated", url

    def fake_login(timeout: float) -> None:
        assert not list(client.jar), "Expired cookies leaked into the new login"
        client.jar.set_cookie(_make_cookie("FWB_RM", "fresh"))

    client._load_page = fake_page
    client._login = fake_login
    www_url = DASHBOARD_URL.replace("https://", "https://www.")
    assert client._authenticated_page(DASHBOARD_URL, 2) == ("authenticated", www_url)
    assert visited == [
        DASHBOARD_URL,
        www_url,
        DASHBOARD_URL,
        www_url,
    ]
    assert client.cookie_header == "FWB_RM=fresh"


def test_accepted_login_without_session_is_transient() -> None:
    client = FastwebClient("user", "password")

    def fake_page(url: str, timeout: float) -> tuple[str, str]:
        raise AuthenticationRequired("session expired")

    client._load_page = fake_page
    client._login = lambda timeout: None
    with pytest.raises(TransientError, match="did not establish"):
        client._authenticated_page(DASHBOARD_URL, 2)
    assert client._login_retry_at > 0


def test_new_browser_session_can_be_loaded_during_login_cooldown(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "session.cookie"
    source.write_text("PHPSESSID=browser-session", encoding="utf-8")
    client = FastwebClient("user", "password", "PHPSESSID=expired", browser_cookie_file=source)
    client._login_retry_at = float("inf")
    login = Mock()
    monkeypatch.setattr(client, "_login", login)

    def load_page(url: str, timeout: float) -> tuple[str, str]:
        if client.cookie_header == "PHPSESSID=browser-session":
            return "authenticated", url
        raise AuthenticationRequired("expired")

    monkeypatch.setattr(client, "_load_page", load_page)
    assert client._authenticated_page(DASHBOARD_URL, 2) == ("authenticated", DASHBOARD_URL)
    assert client._login_retry_at == 0
    login.assert_not_called()


def test_invalid_browser_session_keeps_previous_cookies(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "session.cookie"
    source.write_text("PHPSESSID=expired", encoding="utf-8")
    client = FastwebClient(cookie="PHPSESSID=existing", browser_cookie_file=source)
    load = Mock(side_effect=AuthenticationRequired("expired"))
    monkeypatch.setattr(client, "_load_portal_page", load)

    assert client._load_browser_session(DASHBOARD_URL, 2) is None
    assert client.cookie_header == "PHPSESSID=existing"
    assert client._load_browser_session(DASHBOARD_URL, 2) is None
    load.assert_called_once_with(DASHBOARD_URL, 2)


class _Opener:
    def __init__(self, error: HTTPError) -> None:
        self.error = error

    def open(self, request: Request, timeout: float):
        raise self.error


def _redirect(location: str, url: str = "https://fastweb.it/myfastweb/x/") -> HTTPError:
    return HTTPError(url, 302, "redirect loop", {"Location": location}, None)


def test_login_redirect_loop_requires_auth() -> None:
    client = FastwebClient()
    client._opener = _Opener(_redirect("/myfastweb/accesso/login/"))
    with pytest.raises(AuthenticationRequired):
        client._open(Request(DASHBOARD_URL), 2)


def test_other_redirect_loop_is_described() -> None:
    client = FastwebClient()
    client._opener = _Opener(_redirect("/myfastweb/y/"))
    with pytest.raises(FastwebError, match=r"GET .* \(redirect /myfastweb/x/ to /myfastweb/y/\)"):
        client._open(Request(DASHBOARD_URL), 2)


def test_login_requires_recaptcha(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FastwebClient("user", "password")

    class _Response:
        def __init__(self, body: str) -> None:
            self.body = body.encode()
            self.headers = self

        def get_content_charset(self):
            return "utf-8"

        def read(self, size: int = -1) -> bytes:
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

    pages = iter(
        [
            f'<form id="formLogin"><input name="securityToken" value="{TOKEN}"></form>',
            '{"errorCode": 1, "needRecaptcha": true}',
        ]
    )
    monkeypatch.setattr(client, "_open", lambda request, timeout: _Response(next(pages)))
    with pytest.raises(RecaptchaRequired):
        client._login(2)


def test_settings_write_retries_after_expired_session() -> None:
    client = FastwebClient("user", "password")
    form = {
        "securityToken": TOKEN,
        "notify_led_all": "Y",
        "notify_led_1": "Y",
        "notify_led_2": "Y",
        "notify_buzz": "N",
    }
    forms: list[str] = []
    posts: list[str] = []

    def fake_form(url: str, timeout: float) -> tuple[dict[str, str], str]:
        forms.append(url)
        return {**form, "securityToken": f"token{len(forms)}"}, url

    def fake_post(url: str, referer: str, fields: dict[str, str], timeout: float):
        posts.append(fields["securityToken"])
        if len(posts) == 1:
            raise AuthenticationRequired("expired")
        return {"errorCode": 0}

    client._token = TOKEN
    client._form = fake_form
    client._post_json = fake_post
    result = client.update_led_settings({"buzzer": True})
    assert result["buzzer"] is True
    assert posts == ["token1", "token2"]
    assert forms == [api.LED_SETTINGS_URL, api.LED_SETTINGS_URL]
    assert client._token == TOKEN


def test_user_agent_uses_manifest_version() -> None:
    assert api.USER_AGENT.endswith("/" + api._manifest_version())
    assert api._manifest_version() != "dev"


class _Resp:
    """Minimal response object for the bounded reader and the login flow."""

    def __init__(
        self, body: bytes | str = b"", charset: str | None = "utf-8", error=None,
        url: str = DASHBOARD_URL,
    ):
        self.body = body.encode() if isinstance(body, str) else body
        self.charset = charset
        self.error = error
        self.headers = self
        self.url = url

    def geturl(self) -> str:
        return self.url

    def get_content_charset(self):
        return self.charset

    def read(self, size: int = -1) -> bytes:
        if self.error:
            raise self.error
        return self.body if size < 0 else self.body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        return None


@pytest.mark.parametrize("redirect", [True, False])
def test_dashboard_posts_to_host_that_served_its_token(
    monkeypatch: pytest.MonkeyPatch, redirect: bool
) -> None:
    client = FastwebClient("user", "password", "FWB_RM=existing")
    www_url = DASHBOARD_URL.replace("https://", "https://www.")
    www_ajax = api.AJAX_URL.replace("https://", "https://www.")
    requests: list[tuple[str, str]] = []

    def fake_open(request: Request, timeout: float) -> _Resp:
        requests.append((request.get_method(), request.full_url))
        if request.get_method() == "GET":
            if request.full_url == DASHBOARD_URL and not redirect:
                raise AuthenticationRequired("session expired on this host")
            return _Resp(f'<input name="securityToken" value="{TOKEN}">', url=www_url)
        assert request.get_header("Referer") == www_url
        return _Resp('{"errorCode": 0, "data": {"realtime": 1234}}', url=www_ajax)

    login = Mock()
    monkeypatch.setattr(client, "_open", fake_open)
    monkeypatch.setattr(client, "_login", login)

    assert client.get_realtime()["data"]["realtime"] == 1234
    assert client.get_realtime()["data"]["realtime"] == 1234
    expected = [("GET", DASHBOARD_URL)]
    if not redirect:
        expected.append(("GET", www_url))
    assert requests == [*expected, ("POST", www_ajax), ("POST", www_ajax)]
    login.assert_not_called()
    assert client.cookie_header == "FWB_RM=existing"


def test_led_write_uses_the_host_and_token_of_its_own_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FastwebClient()
    client._token = TOKEN
    www_form = api.LED_SETTINGS_URL.replace("https://", "https://www.")
    www_ajax = api.LED_AJAX_URL.replace("https://", "https://www.")
    monkeypatch.setattr(
        client,
        "_authenticated_page",
        Mock(return_value=(
            '<form id="request_form"><input name="securityToken" value="led-token">'
            '<input name="notify_led_all" value="Y"></form>',
            www_form,
        )),
    )
    post = Mock(return_value={"errorCode": 0})
    monkeypatch.setattr(client, "_post_json", post)

    assert client.update_led_settings({"buzzer": True})["buzzer"]
    url, referer, fields, _ = post.call_args.args
    assert (url, referer, fields["securityToken"]) == (www_ajax, www_form, "led-token")
    assert client._token == TOKEN


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        ConnectionResetError(),
        http.client.RemoteDisconnected("closed"),
        http.client.IncompleteRead(b""),
        ValueError("Invalid header value"),
    ],
)
def test_open_converts_network_errors(error: Exception) -> None:
    client = FastwebClient()
    client._opener = _Opener(error)
    with pytest.raises(FastwebError) as raised:
        client._open(Request(DASHBOARD_URL), 2)
    assert not isinstance(raised.value, AuthenticationRequired)


@pytest.mark.parametrize("second_attempt_succeeds", [True, False])
def test_interrupted_dashboard_read_retries_once(
    monkeypatch: pytest.MonkeyPatch, second_attempt_succeeds: bool
) -> None:
    client = FastwebClient()
    client._token = TOKEN
    response = {"data": {"realtime": 1234}}
    interrupted = InterruptedRequest("RemoteDisconnected")
    post = Mock(side_effect=[interrupted, response if second_attempt_succeeds else interrupted])
    monkeypatch.setattr(client, "_post_json", post)

    if second_attempt_succeeds:
        assert client.get_realtime(timeout=30) == response
    else:
        with pytest.raises(InterruptedRequest):
            client.get_realtime(timeout=30)
    assert [call.args[-1] for call in post.call_args_list] == [30, api.DASHBOARD_RETRY_SECONDS]
    assert client._token == TOKEN


def test_slow_interruption_does_not_retry_dashboard_read(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FastwebClient()
    client._token = TOKEN
    clock = iter([1000.0, 1000.0 + api.DASHBOARD_RETRY_SECONDS])
    monkeypatch.setattr(api, "monotonic", lambda: next(clock))
    post = Mock(side_effect=InterruptedRequest("closed"))
    monkeypatch.setattr(client, "_post_json", post)

    with pytest.raises(InterruptedRequest):
        client.get_realtime()
    post.assert_called_once()


def test_interrupted_settings_write_is_not_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FastwebClient()
    post = Mock(side_effect=InterruptedRequest("closed"))
    monkeypatch.setattr(client, "_post_json", post)

    with pytest.raises(InterruptedRequest):
        client._submit_form(api.LED_SETTINGS_URL, api.LED_AJAX_URL, {"securityToken": TOKEN}, 2)
    post.assert_called_once()


def test_remote_disconnect_is_an_interrupted_request() -> None:
    client = FastwebClient()
    client._opener = _Opener(http.client.RemoteDisconnected("closed"))
    with pytest.raises(InterruptedRequest, match="RemoteDisconnected"):
        client._open(Request(api.AJAX_URL), 2)


@pytest.mark.parametrize("code", [429, 503])
def test_temporary_http_status_is_not_auth_failure(code: int) -> None:
    client = FastwebClient()
    client._opener = _Opener(HTTPError(api.LOGIN_URL, code, "temporary", {}, None))
    with pytest.raises(TransientError, match=str(code)):
        client._open(Request(api.LOGIN_URL), 2)


def test_read_text_is_bounded_and_tolerant() -> None:
    assert api._read_text(_Resp(b"abc", charset="x-bogus")) == "abc"
    assert api._read_text(_Resp(b"a\xffb")) == "a�b"
    with pytest.raises(FastwebError):
        api._read_text(_Resp(b"x" * (api.MAX_RESPONSE_BYTES + 1)))
    with pytest.raises(FastwebError):
        api._read_text(_Resp(error=TimeoutError()))
    with pytest.raises(FastwebError):
        api._read_text(_Resp(error=http.client.IncompleteRead(b"")))


def test_cookie_with_control_characters_is_rejected() -> None:
    with pytest.raises(InvalidAuth):
        parse_cookie_header("FWB_RM=abc\r\nX-Injected: 1")
    with pytest.raises(InvalidAuth):
        FastwebClient(cookie="FWB_RM=abc\ndef")


def test_status_without_data_is_a_fastweb_error() -> None:
    client = FastwebClient()
    client._dashboard_action = lambda *args, **kwargs: {"data": None}
    with pytest.raises(FastwebError):
        client.get_status()


def test_monthly_threshold_parsing() -> None:
    client = FastwebClient()
    base = {field: "Y" for field in api.NOTIFY_BOOL_FIELDS.values()}
    assert client._notification_settings(
        {**base, "monthly_energy_threshold": "1,5"}
    )["monthly_threshold"] == 1.5
    for bad in ("abc", "nan", "inf"):
        with pytest.raises(FastwebError):
            client._notification_settings({**base, "monthly_energy_threshold": bad})


def test_unrecognized_settings_forms_are_rejected() -> None:
    client = FastwebClient()
    with pytest.raises(FastwebError):
        client._led_settings({"securityToken": TOKEN})
    with pytest.raises(FastwebError):
        client._notification_settings({"securityToken": TOKEN})


def _login_pages(monkeypatch: pytest.MonkeyPatch, client: FastwebClient, *responses) -> None:
    pages = iter(
        [f'<form id="formLogin"><input name="securityToken" value="{TOKEN}"></form>']
        + list(responses)
    )

    def fake_open(request: Request, timeout: float):
        page = next(pages)
        if isinstance(page, Exception):
            raise page
        return _Resp(page)

    monkeypatch.setattr(client, "_open", fake_open)


def test_login_uses_the_portals_standard_nonpersistent_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FastwebClient("user", "password")
    requests = Mock(side_effect=[
        _Resp(f'<form id="formLogin"><input name="securityToken" value="{TOKEN}"></form>'),
        _Resp('{"errorCode": 0}'),
    ])
    monkeypatch.setattr(client, "_open", requests)

    client._login(2)
    assert requests.call_count == 2
    login_request = requests.call_args.args[0]
    fields = parse_qs(login_request.data.decode(), keep_blank_values=True)
    assert fields["PersistentLogin"] == [""]


def test_login_server_errors_are_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FastwebClient("user", "password")
    _login_pages(monkeypatch, client, "<html>maintenance</html>")
    with pytest.raises(TransientError):
        client._login(2)
    client = FastwebClient("user", "password")
    _login_pages(monkeypatch, client, '{"errorMessage": "maintenance"}')
    with pytest.raises(TransientError):
        client._login(2)
    client = FastwebClient("user", "password")
    _login_pages(monkeypatch, client, AuthenticationRequired("403"))
    with pytest.raises(TransientError):
        client._login(2)
    client = FastwebClient("user", "password")
    _login_pages(monkeypatch, client, '{"errorCode": 1, "errorMessage": "Bad password"}')
    with pytest.raises(InvalidAuth) as raised:
        client._login(2)
    assert not isinstance(raised.value, TransientError)


def test_working_client_confirms_login_rejection_after_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FastwebClient("user", "password")
    monkeypatch.setattr(client, "_dashboard_action", Mock(return_value={"data": {"realtime": 1}}))
    client.get_realtime()
    clock = [1000.0]
    monkeypatch.setattr(api, "monotonic", lambda: clock[0])
    login = Mock(side_effect=InvalidAuth("Account non valido"))
    monkeypatch.setattr(client, "_login_request", login)

    with pytest.raises(TransientError, match="will retry"):
        client._login(2)
    with pytest.raises(TransientError, match="paused"):
        client._login(2)
    login.assert_called_once_with(2)

    clock[0] += api.LOGIN_RETRY_SECONDS
    with pytest.raises(InvalidAuth, match="Account non valido"):
        client._login(2)
    assert login.call_count == 2

    client.get_realtime()
    with pytest.raises(TransientError, match="will retry"):
        client._login(2)


def test_failed_login_is_not_retried_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FastwebClient("user", "password")
    _login_pages(monkeypatch, client, "<html>maintenance</html>")
    with pytest.raises(TransientError):
        client._login(2)
    opened: list[Request] = []
    monkeypatch.setattr(client, "_open", lambda request, timeout: opened.append(request))
    with pytest.raises(TransientError, match="paused"):
        client._login(2)
    assert not opened
    client._login_retry_at = 0.0  # cooldown over: the login page is requested again
    with pytest.raises((AttributeError, TypeError)):
        client._login(2)
    assert opened


def test_cookie_header_is_stripped_before_validation() -> None:
    assert parse_cookie_header("\tFWB_RM=abc \n") == {"FWB_RM": "abc"}


def test_failed_login_keeps_existing_cookies() -> None:
    client = FastwebClient("user", "password", "FWB_RM=keep")

    def expired(url: str, timeout: float) -> tuple[str, str]:
        raise AuthenticationRequired("expired")

    def blocked(timeout: float) -> None:
        client.jar.set_cookie(_host_cookie("PHPSESSID", "partial", "other.example"))
        raise RecaptchaRequired("captcha")

    client._load_page = expired
    client._login = blocked
    with pytest.raises(RecaptchaRequired):
        client._authenticated_page(DASHBOARD_URL, 2)
    assert client.cookie_header == "FWB_RM=keep"
    assert [cookie.name for cookie in client.jar] == ["FWB_RM"]


def test_redirects_stay_on_fastweb() -> None:
    handler = api._FastwebRedirectHandler()
    request = Request("https://fastweb.it/myfastweb/x/")
    for allowed in ("https://www.fastweb.it/a", "https://fastweb.it/b"):
        assert handler.redirect_request(request, None, 302, "Found", {}, allowed)
    for blocked in ("https://evil.example/a", "http://fastweb.it/a", "https://fastweb.it.evil.it/"):
        with pytest.raises(HTTPError):
            handler.redirect_request(request, None, 302, "Found", {}, blocked)


def test_login_redirect_uri_must_stay_on_fastweb(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FastwebClient("user", "password")
    _login_pages(monkeypatch, client, '{"errorCode": 0, "redirectURI": "https://evil.example/x"}')
    with pytest.raises(FastwebError):
        client._login(2)


def test_latest_samples_sorted_by_instant() -> None:
    # 02:30+02:00 is 00:30Z, before 02:10+01:00 (01:10Z), but sorts after as text.
    latest = _parse_latest(
        {
            "latest": {
                "2026-10-25T02:10:00+01:00": {"power": 2},
                "2026-10-25T02:30:00+02:00": {"power": 1},
                "2026-10-25T03:00:00": {"power": 3},
            }
        }
    )
    assert [sample["power"] for sample in latest] == [1.0, 2.0, 3.0]


def test_cookie_accepts_common_paste_formats() -> None:
    token = "TklK" + "a" * 60 + "%3D%3D"
    for pasted in (token, f"FWB_RM={token}", f'FWB_RM:"{token}"', f"Cookie: FWB_RM={token}"):
        assert parse_cookie_header(pasted) == {"FWB_RM": token}
    parsed = parse_cookie_header('FWB_RM:"a"; wasin = fwnetwork')
    assert parsed == {"FWB_RM": "a", "wasin": "fwnetwork"}


@pytest.mark.parametrize(
    ("changes", "sent_from", "sent_to"),
    [
        # Turning the warning off on its own clears the stored range.
        ({"holiday_mode": False}, "", ""),
        # Saving a range with the warning off keeps the dates the caller sent.
        (
            {
                "holiday_from": date(2026, 8, 1),
                "holiday_to": date(2026, 8, 21),
                "holiday_mode": False,
            },
            "01/08/2026",
            "21/08/2026",
        ),
    ],
)
def test_holiday_warning_off_clears_only_unsent_dates(
    monkeypatch: pytest.MonkeyPatch, changes: dict, sent_from: str, sent_to: str
) -> None:
    client = FastwebClient()
    monkeypatch.setattr(
        client,
        "_authenticated_page",
        Mock(return_value=(
            '<form id="request_form"><input name="securityToken" value="t">'
            '<input name="holiday_mode" value="Y">'
            '<input name="monthly_energy_threshold" value="250">'
            '<input name="holiday_mode_from" value="10/07/2026">'
            '<input name="holiday_mode_to" value="20/07/2026"></form>',
            api.NOTIFY_SETTINGS_URL,
        )),
    )
    post = Mock(return_value={"errorCode": 0})
    monkeypatch.setattr(client, "_post_json", post)

    result = client.update_notification_settings(changes)
    fields = post.call_args.args[2]
    assert (fields["holiday_mode"], fields["holiday_mode_from"], fields["holiday_mode_to"]) == (
        "N",
        sent_from,
        sent_to,
    )
    assert result["holiday_from"] == (date(2026, 8, 1).isoformat() if sent_from else None)
