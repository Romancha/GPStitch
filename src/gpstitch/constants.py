"""Centralized constants for the gpstitch application.

All unit options, defaults, and other shared constants should be defined here.
Values match gopro-dashboard CLI arguments which are then passed to pint.
"""

# =============================================================================
# UNIT DEFAULTS
# =============================================================================

DEFAULT_UNITS_SPEED = "kph"
DEFAULT_UNITS_ALTITUDE = "metre"
DEFAULT_UNITS_DISTANCE = "km"
DEFAULT_UNITS_TEMPERATURE = "degC"
DEFAULT_MAP_STYLE = "osm"

# =============================================================================
# UNIT OPTIONS
# =============================================================================

UNIT_OPTIONS = {
    "speed": {
        "label": "Speed",
        "options": [
            {"value": "kph", "label": "km/h"},
            {"value": "mph", "label": "mph"},
            {"value": "mps", "label": "m/s"},
            {"value": "knot", "label": "knots"},
        ],
        "default": DEFAULT_UNITS_SPEED,
    },
    "altitude": {
        "label": "Altitude",
        "options": [
            {"value": "metre", "label": "Meters"},
            {"value": "foot", "label": "Feet"},
        ],
        "default": DEFAULT_UNITS_ALTITUDE,
    },
    "distance": {
        "label": "Distance",
        "options": [
            {"value": "km", "label": "Kilometers"},
            {"value": "mile", "label": "Miles"},
            {"value": "foot", "label": "Feet"},
            {"value": "nmi", "label": "Nautical Miles"},
        ],
        "default": DEFAULT_UNITS_DISTANCE,
    },
    "temperature": {
        "label": "Temperature",
        "options": [
            {"value": "degC", "label": "Celsius"},
            {"value": "degF", "label": "Fahrenheit"},
            {"value": "kelvin", "label": "Kelvin"},
        ],
        "default": DEFAULT_UNITS_TEMPERATURE,
    },
}

# =============================================================================
# GPX/FIT OPTIONS
# =============================================================================

DEFAULT_GPX_MERGE_MODE = "OVERWRITE"

# Signed fractional timezone offsets in 15-minute quarters. Whole-hour offsets
# are valid from UTC-12 through UTC+14.
KNOWN_FRACTIONAL_TZ_QUARTERS = frozenset({-38, -14, -10, 14, 18, 22, 23, 26, 35, 38, 42, 51, 55})

# =============================================================================
# GPS FILTER DEFAULTS
# =============================================================================
# DOP max matches gopro-dashboard CLI default (10)
# Speed max is higher than CLI default (60) to support motorcycles/cars

DEFAULT_GPS_DOP_MAX = 10.0  # GPS dilution of precision max
DEFAULT_GPS_SPEED_MAX = 200.0  # Max speed in kph to filter outliers
DEFAULT_GPS_TARGET_HZ = 1  # Target GPS sampling rate in Hz (1 = 1 point/sec)

# =============================================================================
# SMOOTH ANIMATION
# =============================================================================
# gopro-dashboard draws the overlay at a fixed 10 FPS. With smooth animation the
# overlay follows the video frame rate, capped so high-speed footage (120/240 FPS)
# does not multiply render time for motion the eye cannot tell apart.
# Overlay-only renders (no video) are always encoded at 30 FPS by gopro-dashboard.

DEFAULT_OVERLAY_FPS = 10.0  # gopro-dashboard's fixed draw rate
MAX_SMOOTH_OVERLAY_FPS = 60.0
OVERLAY_ONLY_SMOOTH_FPS = 30.0

# =============================================================================
# GPS QUALITY THRESHOLDS
# =============================================================================
# Based on GPS accuracy best practices:
# https://gisgeography.com/gps-accuracy-hdop-pdop-gdop-multipath/

DOP_THRESHOLD_EXCELLENT = 2.0  # DOP < 2: Ideal for precise tracking
DOP_THRESHOLD_GOOD = 5.0  # DOP 2-5: Suitable for most applications
DOP_THRESHOLD_MODERATE = 10.0  # DOP 5-10: Acceptable, some accuracy loss
# DOP > 10: Poor/unreliable positioning
# DOP = 99.99: No GPS signal (GoPro default when no lock)

GPS_QUALITY_SCORES = ("excellent", "good", "ok", "poor", "no_signal")

# =============================================================================
# CAIRO AVAILABILITY
# =============================================================================


def is_pycairo_available() -> bool:
    """Check if pycairo is installed and usable."""
    try:
        import cairo  # noqa: F401

        return True
    except ImportError:
        return False


PYCAIRO_INSTALL_HINT = (
    "This layout uses cairo widgets which require pycairo.\n"
    "Install: pipx inject gpstitch pycairo\n"
    "System libraries needed:\n"
    "  Ubuntu/Debian: sudo apt install libcairo2-dev pkg-config python3-dev\n"
    "  macOS: brew install cairo pkg-config"
)
