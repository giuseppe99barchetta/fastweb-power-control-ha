"""Data coordinator for Fastweb Power Control."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
import logging
from pathlib import Path
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.hassio import is_hassio
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    FastwebClient,
    FastwebError,
    InvalidAuth,
    RecaptchaRequired,
    SessionNotEstablished,
    TransientError,
)
from .const import (
    BROWSER_COOKIE_FILE,
    CONF_COOKIE,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

SETTINGS_REFRESH_SECONDS = 600
STATUS_REFRESH_SECONDS = 60
LATEST_REFRESH_SECONDS = 300
# The portal publishes daily totals once a day; hourly polling is plenty.
HISTORY_REFRESH_SECONDS = 3600
# Cached optional data older than this many refresh periods is dropped, so the
# related entities become unavailable instead of reporting stale values.
CACHE_EXPIRY_FACTOR = 3
# Optional portal pages are skipped when realtime polling already took this long
# (for example after a full sign-in), keeping one cycle close to the interval.
OPTIONAL_BUDGET_SECONDS = 90
# A failed optional refresh is retried no sooner than this, not on every cycle.
OPTIONAL_RETRY_SECONDS = 60
_OPTIONAL_REFRESHES = (
    # label, client method, cache attribute, timestamp attribute, interval
    ("settings", "get_settings", "settings", "_last_settings_update", SETTINGS_REFRESH_SECONDS),
    ("status", "get_status", "_status", "_last_status_update", STATUS_REFRESH_SECONDS),
    (
        "recent consumption",
        "get_latest",
        "latest_samples",
        "_last_latest_update",
        LATEST_REFRESH_SECONDS,
    ),
    (
        "consumption history",
        "get_history",
        "history",
        "_last_history_update",
        HISTORY_REFRESH_SECONDS,
    ),
)
# Recent samples never expire: the energy sensor skips samples it already counted,
# and the stale-data sensor reads their age.
_EXPIRING_CACHES = tuple(
    (attr, stamp, interval)
    for _, _, attr, stamp, interval in _OPTIONAL_REFRESHES
    if attr != "latest_samples"
)
RECAPTCHA_ISSUE_ID = "recaptcha_required"
BROWSER_ADDON_SLUG = "fastweb_browser"
# The add-on receives the Fastweb password, so it must come from the local add-on
# folder or from this project's repository, checked by its source URL: the slug
# prefix is only a short hash of that URL and can be forged.
OFFICIAL_REPOSITORY = "github.com/giuseppe99barchetta/fastweb-power-control-ha"
BROWSER_ADDON_PORT = 8099
# Browser sign-ins for one entry are at least this far apart, even across setup retries.
BROWSER_RETRY_SECONDS = 1800
# How long a just-started add-on may take to accept connections.
BROWSER_START_SECONDS = 30
_browser_retry_at: dict[str, float] = {}
LOGGER = logging.getLogger(__package__)

type FastwebConfigEntry = ConfigEntry[FastwebCoordinator]


@callback
def browser_addon_slug(hass: HomeAssistant) -> str | None:
    """Return the slug of the installed Fastweb Browser add-on, if any."""
    if not is_hassio(hass):
        return None
    from homeassistant.components.hassio import get_addons_list, get_store  # noqa: PLC0415

    try:
        addons = get_addons_list(hass) or []
        sources = {repo["slug"]: repo["source"] for repo in get_store(hass)["repositories"]}
    except Exception:  # noqa: BLE001 - Supervisor data not loaded yet
        return None
    for addon in addons:
        slug = addon.get("slug", "")
        repository = addon.get("repository")
        if slug.endswith("_" + BROWSER_ADDON_SLUG) and (
            repository == "local" or _is_official_repository(sources.get(repository, ""))
        ):
            return slug
    return None


def _is_official_repository(source: str) -> bool:
    """Accept the official repository however its URL was typed."""
    url = source.strip().lower().split("#", 1)[0].rstrip("/").removesuffix(".git")
    # Plain http is refused: a network attacker could then swap the add-on's code.
    return url.removeprefix("https://").removeprefix("www.") == OFFICIAL_REPOSITORY


@callback
def _create_recaptcha_issue(hass: HomeAssistant) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        RECAPTCHA_ISSUE_ID,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=RECAPTCHA_ISSUE_ID,
    )


async def _async_wait_for_port(host: str, port: int) -> None:
    deadline = monotonic() + BROWSER_START_SECONDS
    while True:
        try:
            _, writer = await asyncio.open_connection(host, port)
        except OSError:
            if monotonic() > deadline:
                return  # the sign-in request then reports the add-on as unavailable
            await asyncio.sleep(1)
        else:
            writer.close()
            return


@asynccontextmanager
async def running_browser_addon(hass: HomeAssistant, slug: str) -> AsyncIterator[str]:
    """Run the add-on for one sign-in, stopping it afterwards if it was stopped before."""
    from aiohasupervisor import SupervisorError  # noqa: PLC0415
    from aiohasupervisor.models import AddonState  # noqa: PLC0415
    from homeassistant.components.hassio import get_supervisor_client  # noqa: PLC0415

    addons = get_supervisor_client(hass).addons
    host = slug.replace("_", "-")
    # One sign-in at a time: the add-on serves one, and a second caller (a config
    # flow next to a background renewal) must not stop it while the first uses it.
    async with hass.data.setdefault(f"{DOMAIN}_browser_lock", asyncio.Lock()):
        try:
            started_here = (await addons.addon_info(slug)).state != AddonState.STARTED
            if started_here:
                await addons.start_addon(slug)
        except SupervisorError as error:
            raise TransientError("the Fastweb browser add-on could not start") from error
        try:
            await _async_wait_for_port(host, BROWSER_ADDON_PORT)
            yield f"http://{host}:{BROWSER_ADDON_PORT}"
        finally:
            if started_here:
                try:
                    await addons.stop_addon(slug)
                except SupervisorError as error:
                    LOGGER.warning("Unable to stop the Fastweb browser add-on: %s", error)


async def async_renew_with_browser_addon(
    hass: HomeAssistant, client: FastwebClient, slug: str
) -> None:
    """Sign in through the Fastweb Browser add-on."""
    async with running_browser_addon(hass, slug) as url:
        await hass.async_add_executor_job(client.renew_with_browser, url)


class FastwebCoordinator(DataUpdateCoordinator[dict]):
    """Poll Fastweb and coordinate configuration writes."""

    config_entry: FastwebConfigEntry

    def __init__(self, hass: HomeAssistant, entry: FastwebConfigEntry) -> None:
        super().__init__(
            hass,
            logger=LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=entry.options.get(
                    CONF_SCAN_INTERVAL,
                    entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                )
            ),
        )
        self.client = FastwebClient(
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            entry.data.get(CONF_COOKIE, ""),
            browser_cookie_file=Path(hass.config.path(BROWSER_COOKIE_FILE)),
        )
        self._browser_task: asyncio.Task | None = None
        self.settings: dict = {}
        self.latest_samples: list[dict] = []
        self.history: dict = {}
        self._status: dict = {}
        self._last_history_update = 0.0
        self._last_settings_update = 0.0
        self._last_status_update = 0.0
        self._last_latest_update = 0.0
        self._last_attempt: dict[str, float] = {}

    @property
    def settings_age(self) -> float | None:
        """Seconds since the portal settings were last read."""
        if not self._last_settings_update:
            return None
        return monotonic() - self._last_settings_update

    async def _store_authenticated_cookie(self) -> None:
        """Persist the renewable Fastweb cookies without exposing their values."""
        # Reading the cookies takes the client lock, which a request may hold.
        cookie = await self.hass.async_add_executor_job(lambda: self.client.cookie_header)
        if not cookie or cookie == self.config_entry.data.get(CONF_COOKIE, ""):
            return
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_COOKIE: cookie},
        )

    def _browser_renewal_slug(self) -> str | None:
        """Return the add-on slug when a browser renewal may start now."""
        if self._browser_task and not self._browser_task.done():
            return None
        entry_id = self.config_entry.entry_id
        if monotonic() < _browser_retry_at.get(entry_id, 0.0):
            return None
        if not (slug := browser_addon_slug(self.hass)):
            return None
        _browser_retry_at[entry_id] = monotonic() + BROWSER_RETRY_SECONDS
        return slug

    async def _async_browser_renew_and_refresh(self, slug: str) -> None:
        if await self._async_browser_renew(slug):
            await self.async_refresh()

    async def _async_browser_renew(self, slug: str) -> bool:
        LOGGER.info("Fastweb rejected the sign-in; renewing the session with the browser add-on")
        try:
            await async_renew_with_browser_addon(self.hass, self.client, slug)
        except RecaptchaRequired:
            LOGGER.warning("The Fastweb browser add-on was asked for reCAPTCHA")
            _create_recaptcha_issue(self.hass)
            return False
        except FastwebError as error:
            LOGGER.warning("The Fastweb browser add-on could not renew the session: %s", error)
            return False
        return True

    def _expire_cache(self, now: float) -> None:
        for attr, stamp, interval in _EXPIRING_CACHES:
            if getattr(self, attr) and now - getattr(self, stamp) > interval * CACHE_EXPIRY_FACTOR:
                LOGGER.debug("Dropping expired Fastweb cache %s", attr)
                setattr(self, attr, {})

    async def _async_optional(self, label: str, method):
        """Refresh optional portal data without taking realtime power offline."""
        try:
            return await self.hass.async_add_executor_job(method)
        except InvalidAuth:
            raise
        except FastwebError as error:
            LOGGER.warning("Unable to refresh Fastweb %s: %s", label, error)
        except Exception as error:  # noqa: BLE001 - realtime power must survive any bad page
            LOGGER.warning(
                "Unexpected error refreshing Fastweb %s: %s", label, type(error).__name__
            )
            LOGGER.debug("Fastweb %s refresh failure", label, exc_info=True)
        return None

    async def _async_refresh_optional(self, started: float) -> None:
        for label, method, attr, stamp, interval in _OPTIONAL_REFRESHES:
            now = monotonic()
            if now - started >= OPTIONAL_BUDGET_SECONDS:
                LOGGER.debug("Skipping Fastweb %s refresh: cycle time budget used", label)
                return
            if getattr(self, attr) and now - getattr(self, stamp) < interval:
                continue
            if now - self._last_attempt.get(attr, float("-inf")) < OPTIONAL_RETRY_SECONDS:
                continue
            self._last_attempt[attr] = now
            try:
                result = await self._async_optional(label, getattr(self.client, method))
            except InvalidAuth as error:
                # The realtime read succeeded. Let the next realtime poll confirm auth.
                LOGGER.warning("Unable to refresh Fastweb %s: %s", label, error)
                return
            if result:
                setattr(self, attr, result)
                setattr(self, stamp, monotonic())

    async def _async_update_data(self) -> dict:
        try:
            started = monotonic()
            payload = await self.hass.async_add_executor_job(self.client.get_realtime)
            latency_ms = round((monotonic() - started) * 1000)
            await self._async_refresh_optional(started)
        except RecaptchaRequired as error:
            _create_recaptcha_issue(self.hass)
            raise ConfigEntryAuthFailed(str(error)) from error
        except InvalidAuth as error:
            raise ConfigEntryAuthFailed(str(error)) from error
        except SessionNotEstablished as error:
            if slug := self._browser_renewal_slug():
                if self.data is None:
                    # A failed first refresh cancels background tasks, so wait here.
                    if await self._async_browser_renew(slug):
                        return await self._async_update_data()
                else:
                    self._browser_task = self.config_entry.async_create_background_task(
                        self.hass,
                        self._async_browser_renew_and_refresh(slug),
                        "fastweb_browser_renewal",
                    )
            raise UpdateFailed(str(error)) from error
        except FastwebError as error:
            raise UpdateFailed(str(error)) from error
        ir.async_delete_issue(self.hass, DOMAIN, RECAPTCHA_ISSUE_ID)
        self._expire_cache(monotonic())

        data = {
            **payload["data"],
            **self._status,
            "api_latency_ms": latency_ms,
            "last_update": datetime.now(UTC).isoformat(),
            "settings": self.settings,
        }
        maximum_w = max(0.0, float(data.get("realtime_max") or 0) * 1000)
        power_w = max(0.0, float(data["realtime"]))
        data["contracted_power"] = maximum_w / 1000
        if maximum_w:
            data["load_percentage"] = round(power_w / maximum_w * 100, 1)
            data["power_headroom"] = round(maximum_w - power_w)
        await self._store_authenticated_cookie()
        return data

    async def async_set_settings(self, group: str, changes: dict) -> None:
        """Write settings of one group and immediately publish the accepted state."""
        method = {
            "led": self.client.update_led_settings,
            "notifications": self.client.update_notification_settings,
        }.get(group)
        if method is None:
            raise HomeAssistantError(f"Unknown Fastweb settings group: {group}")
        try:
            updated = await self.hass.async_add_executor_job(partial(method, changes))
        except InvalidAuth as error:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(str(error)) from error
        except FastwebError as error:
            raise HomeAssistantError(str(error)) from error

        self.settings = {**self.settings, group: updated}
        self._last_settings_update = monotonic()
        await self._store_authenticated_cookie()
        self.async_set_updated_data({**(self.data or {}), "settings": self.settings})

    async def async_set_setting(self, group: str, key: str, value: object) -> None:
        """Write one setting."""
        await self.async_set_settings(group, {key: value})
