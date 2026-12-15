"""Tests for session renewal through the Fastweb Browser add-on."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
import json
from unittest.mock import AsyncMock, MagicMock, patch

from aiohasupervisor import SupervisorError
from aiohasupervisor.models import AddonState
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.fastweb_power_control import api, config_flow, coordinator
from custom_components.fastweb_power_control.const import DOMAIN

from .conftest import REALTIME

SLUG = "abc123_fastweb_browser"
URL = "http://abc123-fastweb-browser:8099"
COORDINATOR = "custom_components.fastweb_power_control.coordinator"


@asynccontextmanager
async def _running(hass: HomeAssistant, slug: str) -> AsyncIterator[str]:
    assert slug == SLUG
    yield URL


@contextmanager
def _addon() -> Iterator[None]:
    """Report the add-on as installed and run it without a Supervisor."""
    with (
        patch(f"{COORDINATOR}.browser_addon_slug", return_value=SLUG),
        patch(f"{COORDINATOR}.running_browser_addon", _running),
    ):
        yield


def _addon_reply(body: object) -> MagicMock:
    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps(body).encode()
    return response


def test_addon_session_is_verified_before_use() -> None:
    client = api.FastwebClient("user", "secret")
    reply = _addon_reply({"status": "ok", "cookie": "PHPSESSID=browser"})
    with (
        patch.object(api, "urlopen", return_value=reply) as post,
        patch.object(client, "verify_browser_session", return_value=REALTIME) as verify,
    ):
        assert client.renew_with_browser(URL) == REALTIME
    request = post.call_args.args[0]
    assert request.full_url == URL + "/session"
    assert json.loads(request.data) == {"username": "user", "password": "secret"}
    verify.assert_called_once_with("PHPSESSID=browser")


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ({"status": "recaptcha"}, api.RecaptchaRequired),
        ({"status": "failed"}, api.TransientError),
        ({"status": "ok", "cookie": ""}, api.TransientError),
        (["unexpected"], api.TransientError),
    ],
)
def test_addon_failure_never_installs_a_session(reply: object, error: type) -> None:
    client = api.FastwebClient("user", "secret")
    with (
        patch.object(api, "urlopen", return_value=_addon_reply(reply)),
        patch.object(client, "verify_browser_session") as verify,
        pytest.raises(error),
    ):
        client.renew_with_browser(URL)
    verify.assert_not_called()


def test_unreachable_addon_is_transient() -> None:
    with (
        patch.object(api, "urlopen", side_effect=OSError("down")),
        pytest.raises(api.TransientError, match="unavailable"),
    ):
        api.FastwebClient("user", "secret").renew_with_browser(URL)


def test_browser_candidate_does_not_replace_session_when_realtime_fails() -> None:
    client = api.FastwebClient(cookie="PHPSESSID=previous")
    client._token = "previous-token"
    client._login_retry_at = 100
    with (
        patch.object(client, "_load_portal_page", return_value=(
            '<input name="securityToken" value="token">',
            api.DASHBOARD_URL.replace("://", "://www."),
        )),
        patch.object(client, "_post_json", side_effect=api.AuthenticationRequired("expired")),
        patch.object(client, "_login") as native,
        pytest.raises(api.TransientError, match="failed verification"),
    ):
        client.verify_browser_session("PHPSESSID=browser")
    native.assert_not_called()
    assert client.cookie_header == "PHPSESSID=previous"
    assert client._dashboard_url == api.DASHBOARD_URL
    assert client._token == "previous-token"
    assert client._login_retry_at == 100


OFFICIAL = "https://github.com/giuseppe99barchetta/fastweb-power-control-ha"
STORE = {
    "repositories": [
        {"slug": "076a3632", "source": OFFICIAL},
        {"slug": "57b89a82", "source": OFFICIAL.upper() + ".git/"},
        {"slug": "1750247c", "source": OFFICIAL.replace("https://", "https://www.") + "#dev"},
        # A third-party repository whose slug hash happens to look official.
        {"slug": "abc123", "source": "https://github.com/someone/fastweb-power-control-ha-fork"},
        {"slug": "local", "source": "local"},
    ]
}


def _installed(repository: str) -> dict:
    return {"slug": f"{repository}_fastweb_browser", "repository": repository}


@pytest.mark.parametrize(
    ("addons", "expected"),
    [
        ([_installed("076a3632")], "076a3632_fastweb_browser"),
        ([_installed("57b89a82")], "57b89a82_fastweb_browser"),
        ([_installed("1750247c")], "1750247c_fastweb_browser"),
        ([_installed("local")], "local_fastweb_browser"),
        # The same add-on name from any other repository never gets the password.
        ([_installed("abc123")], None),
        ([_installed("ffff0000")], None),
        ([_installed("abc123"), _installed("076a3632")], "076a3632_fastweb_browser"),
        ([{"slug": "core_mosquitto", "repository": "core"}], None),
    ],
)
async def test_addon_is_found_only_in_trusted_repositories(
    hass: HomeAssistant, addons: list[dict], expected: str | None
) -> None:
    with (
        patch(f"{COORDINATOR}.is_hassio", return_value=True),
        patch("homeassistant.components.hassio.get_addons_list", return_value=addons),
        patch("homeassistant.components.hassio.get_store", return_value=STORE),
    ):
        assert coordinator.browser_addon_slug(hass) == expected


@pytest.mark.parametrize(
    "source",
    [
        OFFICIAL.replace("https://", "http://"),
        OFFICIAL + ".evil.com",
        OFFICIAL + "@evil.com/x",
        OFFICIAL + "?x=1",
        "https://gitlab.com/giuseppe99barchetta/fastweb-power-control-ha",
        "git@github.com:giuseppe99barchetta/fastweb-power-control-ha.git",
        "",
    ],
)
def test_lookalike_repositories_are_not_official(source: str) -> None:
    assert not coordinator._is_official_repository(source)


async def test_no_supervisor_means_no_addon(hass: HomeAssistant) -> None:
    assert coordinator.browser_addon_slug(hass) is None


def _supervisor(state: AddonState) -> MagicMock:
    supervisor = MagicMock()
    supervisor.addons.addon_info = AsyncMock(return_value=MagicMock(state=state))
    supervisor.addons.start_addon = AsyncMock()
    supervisor.addons.stop_addon = AsyncMock()
    return supervisor


@pytest.mark.parametrize(
    ("state", "starts"), [(AddonState.STOPPED, True), (AddonState.STARTED, False)]
)
async def test_addon_runs_only_for_the_sign_in(
    hass: HomeAssistant, state: AddonState, starts: bool
) -> None:
    supervisor = _supervisor(state)
    with (
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=supervisor),
        patch(f"{COORDINATOR}._async_wait_for_port") as wait,
        pytest.raises(RuntimeError),
    ):
        async with coordinator.running_browser_addon(hass, SLUG) as url:
            assert url == URL
            raise RuntimeError("sign-in failed")
    wait.assert_awaited_once_with("abc123-fastweb-browser", 8099)
    # An add-on the user left running stays running; one started here is always stopped.
    assert supervisor.addons.start_addon.await_count == starts
    assert supervisor.addons.stop_addon.await_count == starts


async def test_concurrent_sign_ins_share_one_addon_run_at_a_time(hass: HomeAssistant) -> None:
    supervisor = _supervisor(AddonState.STOPPED)
    events: list[str] = []

    async def use(name: str) -> None:
        async with coordinator.running_browser_addon(hass, SLUG):
            events.append(f"{name} in")
            await asyncio.sleep(0)
            events.append(f"{name} out")

    with (
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=supervisor),
        patch(f"{COORDINATOR}._async_wait_for_port"),
    ):
        await asyncio.gather(use("a"), use("b"))
    # The second sign-in never runs while the first can still stop the add-on.
    assert events == ["a in", "a out", "b in", "b out"]
    assert supervisor.addons.start_addon.await_count == 2
    assert supervisor.addons.stop_addon.await_count == 2


async def test_addon_that_cannot_start_is_transient(hass: HomeAssistant) -> None:
    supervisor = _supervisor(AddonState.STOPPED)
    supervisor.addons.start_addon.side_effect = SupervisorError("no")
    with (
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=supervisor),
        pytest.raises(api.TransientError, match="could not start"),
    ):
        async with coordinator.running_browser_addon(hass, SLUG):
            pass
    supervisor.addons.stop_addon.assert_not_called()


async def test_setup_waits_for_the_browser_when_sign_in_is_rejected(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    good = mock_client.get_realtime.side_effect
    mock_client.get_realtime.side_effect = [api.SessionNotEstablished("rejected"), good()]
    config_entry.add_to_hass(hass)
    with _addon():
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    mock_client.renew_with_browser.assert_called_once_with(URL)


async def test_browser_backoff_survives_renewal_and_setup_retries(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    # The renewed session does not hold, so setup keeps failing and is retried.
    mock_client.get_realtime.side_effect = api.SessionNotEstablished("rejected")
    config_entry.add_to_hass(hass)
    with _addon():
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        assert config_entry.state is ConfigEntryState.SETUP_RETRY
        await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    mock_client.renew_with_browser.assert_called_once_with(URL)


async def test_polling_renews_in_background_with_backoff(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    fastweb = config_entry.runtime_data
    mock_client.get_realtime.side_effect = api.SessionNotEstablished("rejected")
    mock_client.renew_with_browser.side_effect = api.TransientError("browser failed")
    with _addon():
        for _ in range(2):
            await fastweb.async_refresh()
            await hass.async_block_till_done()
    assert not fastweb.last_update_success
    mock_client.renew_with_browser.assert_called_once_with(URL)


async def test_successful_background_renewal_refreshes_data(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    fastweb = config_entry.runtime_data
    good = mock_client.get_realtime.side_effect
    mock_client.get_realtime.side_effect = [api.SessionNotEstablished("rejected"), good()]
    with _addon():
        await fastweb.async_refresh()
        await hass.async_block_till_done()
    assert fastweb.last_update_success
    mock_client.renew_with_browser.assert_called_once_with(URL)


async def test_browser_recaptcha_raises_a_repair(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.get_realtime.side_effect = api.SessionNotEstablished("rejected")
    mock_client.renew_with_browser.side_effect = api.RecaptchaRequired("captcha")
    with _addon():
        await config_entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, coordinator.RECAPTCHA_ISSUE_ID)


async def test_setup_form_falls_back_to_the_browser_addon(hass: HomeAssistant) -> None:
    data = {"username": "user", "password": "secret"}
    with patch.object(config_flow, "FastwebClient") as client_class:
        client = client_class.return_value
        client.get_realtime.side_effect = api.SessionNotEstablished("rejected")
        client.cookie_header = "FWB_RM=browser"
        with pytest.raises(api.SessionNotEstablished):
            await config_flow._validate(hass, data)
        with patch.object(config_flow, "browser_addon_slug", return_value=SLUG), _addon():
            assert await config_flow._validate(hass, data) == "FWB_RM=browser"
    client.renew_with_browser.assert_called_once_with(URL)
