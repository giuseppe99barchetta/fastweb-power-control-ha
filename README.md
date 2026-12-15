<p align="center">
  <img src="custom_components/fastweb_power_control/brand/logo.png" alt="Fastweb" width="226">
</p>

# Fastweb Power Control for Home Assistant (HACS Custom Integration)

[Italiano](README.it.md)

An unofficial custom integration for reading and configuring Fastweb Power
Control from Home Assistant. It uses the same private endpoints as the
MyFastweb portal, with no MQTT or external Python dependencies. A manually
copied session cookie is available as a fallback when Fastweb blocks automatic
sign-in.

> This project is not affiliated with or supported by Fastweb. The API is not
> public and may change without notice.

## Available entities

- **Sensors and controls:** realtime power, today's peak power, cumulative
  Energy-dashboard consumption, contracted power, percentage used, and
  available power;
- **History:** consumption of the last day, last 7 and last 30 days, plus the
  portal's per-appliance estimate (fridge, washing machine, standby, …),
  refreshed hourly;
- **Alerts:** a configurable near-power-limit warning and a **Portal
  notification** event fired for every new Fastweb notification (power limit
  exceeded, supply interruption, …) with its title and message;
- **Configuration:** LEDs, buzzer, Fastweb notifications, monthly threshold,
  and holiday-mode dates;
- **Diagnostics:** Plug connectivity, stale data, API response time, last
  update, and unread notifications.

Settings are refreshed periodically and immediately after every command. Plug
status and settings that Fastweb stops returning become unavailable after a few
refresh periods instead of showing stale values. Contractual service
deactivation is deliberately not exposed in Home Assistant.

## Services and blueprint

`fastweb_power_control.set_holiday_period` writes both holiday dates and the
holiday-mode warning in one request, so the portal never sees an invalid
range:

```yaml
action: fastweb_power_control.set_holiday_period
data:
  start: "2026-08-01"
  end: "2026-08-21"
  enable: true
```

The [load shedding blueprint](blueprints/automation/fastweb_power_control/power_limit_load_shedding.yaml)
turns off selected loads when the contracted power usage stays above a
threshold, and can send a notification.

## Install with HACS

[![Open the Fastweb Power Control repository in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=giuseppe99barchetta&repository=fastweb-power-control-ha&category=integration)

1. In HACS, search for **Fastweb Power Control** and download it.
   If it does not appear yet, open **⋮ → Custom repositories** and add
   `https://github.com/giuseppe99barchetta/fastweb-power-control-ha` as an
   **Integration** repository first.
2. Restart Home Assistant.
3. Open **Settings → Devices & services → Add integration** and select
   **Fastweb Power Control**.
4. Enter your MyFastweb username, password, and update interval. If automatic
   sign-in is blocked after a reCAPTCHA, also enter the optional **Session
   cookie** as described below.

The interval and power warning threshold can later be changed through
**Configure** (update interval 10-300 seconds, default 30; power warning
threshold 50-100 %, default 90); credentials and the session cookie through
**Reconfigure**. Home Assistant 2026.3 or later is required.

The interval controls how often Home Assistant polls Fastweb, not how often
Fastweb produces a new sample. Fastweb may keep the same value for about one
minute, so two consecutive reads can match with a 30-second interval. Use 60
seconds to avoid redundant requests, or 30 seconds to detect the next sample
sooner.

Download the complete diagnostic report from the integration page using
**⋮ → Download diagnostics**; it is not an entity. Credentials, cookies, and
tokens are not included.

## Authentication and cookie renewal

The setup flow verifies credentials immediately. The integration:

1. keeps a Fastweb session and its cookies in the configuration entry;
2. automatically applies every received `Set-Cookie` header;
3. reuses a saved session while the portal accepts it;
4. opens a new standard session with **Remember me** disabled when it expires;
5. starts Home Assistant’s reauthentication flow when credentials are no
   longer valid.

Normally no cookie is needed. If the portal returns to the sign-in page after
automatic login or asks for reCAPTCHA, you can restore the integration with a
fresh browser session.

1. Sign in to MyFastweb in a browser, open **Consumi Power Control**, and
   check that the page shows the current power reading.
2. In the browser's developer tools, open **Network**, reload the page,
   and select a successful request to
   `/myfastweb/abbonamento/consumi-power-control/ajax/`.
3. Copy the full value of the request's `Cookie` header into **Session
   cookie** in **Reconfigure** or **Reauthenticate**.

Treat the value as a credential and keep it private. The integration saves
session updates received from the portal and excludes them from diagnostics.
If the session expires and automatic login still fails, repeat these steps.

### Optional Chromium renewal

Native sign-in remains the default. You can run the helper periodically from
a separate computer with Python, Node.js 22+, and Chromium, Chrome, or Edge.

```powershell
python tools/fastweb_power_control.py --credentials-file fastweb_power_control.credentials --browser "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe" --cookie-file "HA_CONFIG_PATH/fastweb_power_control.cookie"
```

Use the Home Assistant configuration directory, which can be on a private
share. The helper opens Chromium only when the file is missing or the session
is rejected. It replaces the file after verifying a consumption reading. Home
Assistant reads it when the current session next fails. If Fastweb displays
reCAPTCHA, finish signing in from an interactive browser and use the manual steps.

#### Automatic renewal with the Fastweb Browser add-on

On Home Assistant OS or Supervised you can let Home Assistant renew the session
by itself, with no cookie to copy and no computer to keep on:

1. Add the repository to your add-on store with this button:

   [![Add the Fastweb Browser repository to the add-on store](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fgiuseppe99barchetta%2Ffastweb-power-control-ha)

   Or go to **Settings > Add-ons > Add-on store**, open the menu, choose
   **Repositories** and add `https://github.com/giuseppe99barchetta/fastweb-power-control-ha`.
   HACS installs only the integration, not the add-on.
2. Install **Fastweb Browser**. You do not need to start it.

There is nothing else to configure. The integration finds the add-on on its own,
starts it only for a sign-in and stops it again afterwards. If you start the
add-on yourself, the integration leaves it running.
When Fastweb accepts the credentials but still sends the integration back to the
sign-in page, the integration asks the add-on to sign in with a headless Chromium.
It checks a reading with the new session before using it, and it saves the
session like a normal sign-in. This also works during the initial setup. A
failed attempt is not repeated for 30 minutes. If Fastweb shows reCAPTCHA,
Home Assistant raises a repair: finish signing in from a browser and use the
manual steps.

The add-on is only reachable from Home Assistant's internal network and does not
store credentials: Home Assistant sends them for each sign-in. Chromium runs
without its own sandbox inside the add-on container, which isolates it instead.
Because it receives your password, the integration only uses the add-on from this
repository or a copy in the local `addons` folder.

## Energy in kWh

Cumulative consumption is calculated from Fastweb's timestamped power samples,
restored after restarts, and can be selected directly as grid consumption in
the **Energy** dashboard. Gaps longer than ten minutes are not estimated.

## Manual installation

Copy `custom_components/fastweb_power_control` to Home Assistant’s
`/config/custom_components/` directory, restart Home Assistant, and add the
integration from the UI.

## Diagnostic client

```powershell
python .\tools\fastweb_power_control.py `
  --credentials-file .\fastweb_power_control.credentials
```

The credentials file is excluded from Git and contains:

```json
{"username":"YOUR_USERNAME","password":"YOUR_PASSWORD"}
```

## MQTT and direct Plug access

The tested Plug exposes no common local TCP ports. DNS requests include the
broker `mqtt.prod.smart-power-control.digiwatt.energy`. It accepts TLS on ports
8883 and 443 but rejects anonymous and arbitrary credentials: provisioned
identities, tokens or certificates, and authorized topics are required.

Router captures reveal destinations and timing, while TLS 1.3 protects
payloads and credentials. The MyFastweb API is therefore currently the most
practical and maintainable route. The remaining research alternative is the
Android app provisioning flow during a new Plug pairing.

## Support the project

If this integration is useful to you, you can support its development by
buying me a coffee on Ko-fi.

<p align="center">
  <a href="https://ko-fi.com/ciuse99">
    <img src="https://ko-fi.com/img/githubbutton_sm.svg" alt="Support me on Ko-fi">
  </a>
</p>

## Development

```bash
pip install -r requirements_test.txt
python -m pytest
python -m ruff check .
```

The tests need Python 3.14 and Home Assistant's test harness, which builds on
Linux, macOS, or WSL. The GitHub workflow runs HACS Action, hassfest, Ruff,
and the tests on every push and pull request.
