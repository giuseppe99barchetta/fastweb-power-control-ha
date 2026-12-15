"""Constants for Fastweb Power Control."""

DOMAIN = "fastweb_power_control"
CONF_COOKIE = "cookie"
BROWSER_COOKIE_FILE = "fastweb_power_control.cookie"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_WARNING_THRESHOLD = "warning_threshold"
DEFAULT_SCAN_INTERVAL = 30
DEFAULT_WARNING_THRESHOLD = 90


def trapezoid_kwh(previous_w: float, current_w: float, elapsed_seconds: float) -> float:
    """Convert two power samples and their interval to consumed kWh."""
    average_w = max(0.0, (previous_w + current_w) / 2)
    return average_w * max(0.0, elapsed_seconds) / 3_600_000

