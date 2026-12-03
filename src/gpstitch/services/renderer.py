"""Preview rendering service using gopro_overlay."""

import asyncio
import base64
import datetime
import io
import logging
import os
import re
import shlex
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from gopro_overlay import timeseries_process
from PIL import Image, ImageFont

from gpstitch.config import settings
from gpstitch.constants import (
    DEFAULT_GPS_DOP_MAX,
    DEFAULT_GPS_SPEED_MAX,
    DEFAULT_GPS_TARGET_HZ,
    DEFAULT_OVERLAY_FPS,
    DEFAULT_UNITS_ALTITUDE,
    DEFAULT_UNITS_DISTANCE,
    DEFAULT_UNITS_SPEED,
    DEFAULT_UNITS_TEMPERATURE,
    KNOWN_FRACTIONAL_TZ_QUARTERS,
    MAX_SMOOTH_OVERLAY_FPS,
    OVERLAY_ONLY_SMOOTH_FPS,
    PYCAIRO_INSTALL_HINT,
    UNIT_OPTIONS,
    is_pycairo_available,
)
from gpstitch.models.schemas import normalize_exclude_list
from gpstitch.scripts.gopro_dashboard_wrapper import (
    TS_DJI_META_SOURCE_ARG,
    TS_FONT_INDEX_ARG,
    TS_NOVATEK_SOURCE_ARG,
    TS_ODO_OFFSET_ARG,
    TS_OVERLAY_FPS_ARG,
    TS_SRT_SOURCE_ARG,
    TS_SRT_VIDEO_ARG,
)
from gpstitch.services.ffprobe_tags import parse_creation_time

logger = logging.getLogger(__name__)

# Apply runtime patches if enabled
if settings.enable_gopro_patches:
    from gpstitch.patches import apply_patches

    apply_patches()

# Thread pool for running sync code that uses asyncio (geotiler)
_executor = ThreadPoolExecutor(max_workers=2)


# Shared font list for consistency between preview and CLI render
_FONTS_TO_TRY = [
    # Standard Roboto font (may be installed)
    "Roboto-Medium.ttf",
    # macOS system fonts
    "/Library/Fonts/SF-Pro.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Geneva.ttf",
    "/System/Library/Fonts/Monaco.ttf",
    "/Library/Fonts/Arial.ttf",
    # Linux common fonts
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    # Windows fonts
    "C:/Windows/Fonts/arial.ttf",
    # Generic names (PIL will search system paths)
    "Arial",
    "Helvetica",
]


def _find_available_font(font: str | None = None, font_index: int = 0) -> tuple[str | None, int]:
    """Find the font file and face index to render with. Used by both preview and CLI render.

    A user-selected ``font`` (with ``font_index`` for a face of a .ttc collection) wins
    when it still loads; otherwise (not chosen, or uninstalled since) the first available
    font from ``_FONTS_TO_TRY``, face 0.
    """
    from pathlib import Path

    if font:
        try:
            ImageFont.truetype(font=font, size=12, index=font_index)
            return font, font_index
        except OSError as e:
            logger.warning("Selected font %s can't be loaded (%s), falling back to auto-detected font", font, e)

    for candidate in _FONTS_TO_TRY:
        path = Path(candidate)
        if path.is_absolute() and path.exists():
            return str(path), 0
        # For non-absolute paths, try to find via font loader
        try:
            from gopro_overlay.font import load_font

            load_font(candidate)
            return candidate, 0  # Font name is valid
        except (OSError, ImportError):
            continue

    return None, 0


def _load_font_with_fallback(font: str | None = None, font_index: int = 0):
    """Load the font chosen by ``_find_available_font``, so preview matches the CLI render."""
    font_path, face_index = _find_available_font(font, font_index)
    if font_path:
        try:
            # Same as gopro_overlay.font.load_font (size 32), plus the face index
            return ImageFont.truetype(font=font_path, size=32, index=face_index)
        except OSError as e:
            logger.warning("Could not load font %s: %s", font_path, e)

    # Last resort - use default PIL font
    return ImageFont.load_default()


@dataclass
class LayoutComponent:
    """A named component inside a layout XML."""

    name: str
    label: str
    parent: str | None = None


@dataclass
class LayoutInfo:
    """Information about an available layout."""

    name: str
    display_name: str
    width: int
    height: int
    requires_cairo: bool = False
    components: list[LayoutComponent] = field(default_factory=list)


def _discover_local_layouts() -> list[str]:
    """Discover layout names from the gpstitch layouts/ directory."""
    layouts_dir = Path(__file__).parent.parent / "layouts"
    if not layouts_dir.is_dir():
        return []
    return sorted(p.stem for p in layouts_dir.glob("*.xml"))


def _read_canvas_dims_from_sidecar(layout_xml_path: str | Path) -> tuple[int, int] | None:
    """Read canvas width/height from the sidecar JSON metadata of a custom template.

    Custom templates saved from the Advanced Mode editor are stored as two files:
    ``{name}.xml`` (the layout) and ``{name}.json`` (metadata including canvas dimensions
    the user set in the editor). This helper reads the sidecar to recover those
    dimensions so the render command can pass ``--overlay-size`` matching the editor
    canvas — preventing the widget-shift bug where pixel-absolute coordinates designed
    for one canvas size got rendered onto a different-size overlay.

    Returns (width, height) on success, or None when:
    - the XML path has no sidecar JSON (raw XML / pre-fix templates)
    - the JSON is malformed
    - the JSON doesn't contain ``canvas_width`` and ``canvas_height`` keys
    - the values are non-integer

    Callers must treat None as "fall back to the default behavior".
    """
    import json as _json

    xml_path = Path(layout_xml_path)
    sidecar_path = xml_path.with_suffix(".json")
    if not sidecar_path.is_file():
        return None
    try:
        data = _json.loads(sidecar_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.debug("Could not read template sidecar %s: %s", sidecar_path, e)
        return None
    try:
        width = int(data["canvas_width"])
        height = int(data["canvas_height"])
    except (KeyError, TypeError, ValueError) as e:
        logger.debug("Template sidecar %s missing canvas dims: %s", sidecar_path, e)
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


def _resolve_canvas_dims(layout: str, layout_xml_path: str | Path | None) -> tuple[int, int]:
    """Resolve the canvas dimensions a render should use for ``--overlay-size``.

    Priority: sidecar JSON of a custom template > named layout lookup > first available
    layout. Custom templates are passed as ``layout="xml"`` with ``layout_xml_path``, so
    without the sidecar they never match a named layout and land on the fallback.
    """
    if layout_xml_path:
        sidecar_dims = _read_canvas_dims_from_sidecar(layout_xml_path)
        if sidecar_dims is not None:
            return sidecar_dims

    layouts = get_available_layouts()
    layout_info = next((info for info in layouts if info.name == layout), layouts[0])
    return layout_info.width, layout_info.height


_COMPONENT_LABELS = {
    "big_mph": "Speed",
    "big_kph": "Speed",
    "gps_info": "GPS Info",
    "gps-lock": "GPS Lock",
    "date_and_time": "Date & Time",
    "date_time": "Date & Time",
    "camera_info": "Camera Info",
    "camera_info_2": "Camera Info 2",
}

_COMPONENT_UPPERCASE_WORDS = {"gps", "dji"}


def _read_layout_xml(name: str) -> str | None:
    """Read raw XML content for a local or gopro-overlay built-in layout."""
    local_path = Path(__file__).parent.parent / "layouts" / f"{name}.xml"
    if local_path.exists():
        try:
            return local_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    try:
        from importlib.resources import as_file, files

        from gopro_overlay import layouts as gopro_layouts

        ref = files(gopro_layouts) / f"{name}.xml"
        with as_file(ref) as path:
            return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None


def _format_component_label(name: str) -> str:
    """Format an XML component name into a human-readable label."""
    if name in _COMPONENT_LABELS:
        return _COMPONENT_LABELS[name]
    words = name.replace("_", " ").replace("-", " ").split()
    return " ".join(w.upper() if w.lower() in _COMPONENT_UPPERCASE_WORDS else w.title() for w in words)


def _extract_layout_components(xml_content: str) -> list[LayoutComponent]:
    """Extract named components from a layout XML in document order.

    Walks the entire XML tree so named widgets nested inside unnamed containers
    (e.g. ``<translate>``) are discovered with their nearest named ancestor as
    ``parent``.
    """
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as exc:
        logger.warning("Could not parse layout XML for component extraction: %s", exc)
        return []

    components: list[LayoutComponent] = []
    seen: set[str] = set()

    def _walk(element: ET.Element, nearest_named_parent: str | None) -> None:
        raw_name = element.attrib.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        valid_name = bool(name) and not name.startswith("-") and not any(ch.isspace() for ch in name)
        if valid_name:
            if name not in seen:
                seen.add(name)
                components.append(
                    LayoutComponent(
                        name=name,
                        label=_format_component_label(name),
                        parent=nearest_named_parent,
                    )
                )
            next_parent: str | None = name
        else:
            next_parent = nearest_named_parent

        for child in element:
            _walk(child, next_parent)

    _walk(root, None)
    return components


def _layout_requires_cairo(name: str) -> bool:
    """Check if a layout XML contains cairo widgets."""
    content = _read_layout_xml(name)
    return "cairo" in content.lower() if content is not None else False


def get_available_layouts() -> list[LayoutInfo]:
    """Get list of available layouts with their metadata."""
    layouts = []

    # Auto-discover custom layouts from layouts/ directory, then add gopro-overlay built-ins
    local_layouts = _discover_local_layouts()
    builtin_layouts = [
        "default-1920x1080",
        "default-2688x1512",
        "default-2704x1520",
        "default-3840x2160",
        "moto_1080",
        "moto_1080_2bars",
        "moto_1080_needle",
        "moto_2160",
        "moto_2160_2bars",
        "moto_2160_needle",
        "power-1920x1080",
        "example",
        "example-2",
    ]
    layout_names = local_layouts + builtin_layouts

    for name in layout_names:
        width, height = _parse_resolution(name)
        display_name = _format_display_name(name)
        xml_content = _read_layout_xml(name)
        requires_cairo = "cairo" in xml_content.lower() if xml_content is not None else False
        components = _extract_layout_components(xml_content) if xml_content is not None else []
        layouts.append(
            LayoutInfo(
                name=name,
                display_name=display_name,
                width=width,
                height=height,
                requires_cairo=requires_cairo,
                components=components,
            )
        )

    return layouts


def _parse_resolution(name: str) -> tuple[int, int]:
    """Parse resolution from layout name."""
    # Try to extract WIDTHxHEIGHT pattern
    match = re.search(r"(\d+)x(\d+)", name)
    if match:
        return int(match.group(1)), int(match.group(2))

    # Handle moto layouts
    if "2160" in name:
        return 3840, 2160
    elif "1080" in name:
        return 1920, 1080

    # Default fallback
    return 1920, 1080


_UPPERCASE_WORDS = {"dji"}


def _format_display_name(name: str) -> str:
    """Format layout name for display."""
    # Replace underscores and hyphens with spaces
    display = name.replace("_", " ").replace("-", " ")
    # Capitalize words, keeping known abbreviations uppercase
    words = display.split()
    return " ".join(w.upper() if w.lower() in _UPPERCASE_WORDS else w.title() for w in words)


def _resolve_layout_path(layout: str) -> Path:
    """Resolve layout path, checking gpstitch layouts first.

    Layouts in src/gpstitch/layouts/ take priority over gopro-overlay built-ins.
    """
    local = Path(__file__).parent.parent / "layouts" / f"{layout}.xml"
    if local.exists():
        return local
    return Path(layout)


def _resolve_gopro_overlay_layout_path(layout: str) -> Path:
    """Resolve XML path for a gopro-overlay built-in layout."""
    from importlib.resources import files

    from gopro_overlay import layouts

    xml_path = Path(str(files(layouts) / f"{layout}.xml"))
    if not xml_path.exists():
        raise ValueError(f"Layout '{layout}' not found in gopro_overlay package (looked for {xml_path})")
    return xml_path


def get_available_units() -> dict:
    """Get available unit options from centralized constants."""
    return UNIT_OPTIONS


def get_available_map_styles() -> list[dict]:
    """Get available map styles from gopro_overlay."""
    from gopro_overlay.geo import available_map_styles

    # Map styles that require API keys (by prefix)
    API_KEY_PREFIXES = ["tf-", "geo-"]

    styles = available_map_styles()
    result = []
    for style in styles:
        # Format display name
        display_name = style.replace("-", " ").replace("_", " ").title()

        # Check if this style requires an API key
        requires_api_key = any(style.startswith(prefix) for prefix in API_KEY_PREFIXES)

        result.append(
            {
                "name": style,
                "display_name": display_name,
                "requires_api_key": requires_api_key,
            }
        )
    return result


# Explicit ffmpeg muxers (`-f <format>`) mapped to the extension they need.
_FORMAT_CONTAINER_EXTENSIONS = {
    "mov": ".mov",
    "matroska": ".mkv",
    "webm": ".webm",
    "mp4": ".mp4",
    "avi": ".avi",
    "mxf": ".mxf",
    "gif": ".gif",
}

# Video codecs whose output requires a non-default container, mapped to the
# extension they need. Anything not listed here defaults to .mp4.
_CODEC_CONTAINER_EXTENSIONS = {
    "png": ".mov",  # lossless PNG frames → QuickTime (Final Cut Pro / DaVinci Resolve)
    "vp8": ".webm",
    "vp9": ".webm",
    "libvpx": ".webm",
    "libvpx-vp9": ".webm",
    "prores": ".mov",
    "prores_ks": ".mov",
    "prores_aw": ".mov",
    "dnxhd": ".mov",
    "dnxhr": ".mov",
    "ffv1": ".mkv",
    "gif": ".gif",
}


def _arg_value(args: list, *flags: str) -> str | None:
    """Return the value following the first occurrence of any of ``flags``.

    e.g. ``_arg_value(["-vcodec", "png"], "-vcodec", "-c:v")`` → ``"png"``.
    Returns None if no flag is present (or it has no following value).
    """
    for flag, value in zip(args, args[1:], strict=False):
        if flag in flags:
            return value
    return None


def _vcodec_from_output_args(output_args: list) -> str | None:
    """Extract the video codec (``-vcodec``/``-c:v``) from ffmpeg output args."""
    return _arg_value(output_args, "-vcodec", "-c:v")


def _extension_for_output_args(output_args: list) -> str | None:
    """Infer the required container extension from ffmpeg output args.

    An explicit ``-f <format>`` muxer wins over codec inference; otherwise the
    video codec (``-vcodec``/``-c:v``) decides. Returns None when the default
    (``.mp4``) is appropriate.
    """
    fmt = _arg_value(output_args, "-f")
    if fmt in _FORMAT_CONTAINER_EXTENSIONS:
        return _FORMAT_CONTAINER_EXTENSIONS[fmt]
    codec = _vcodec_from_output_args(output_args)
    if codec is None:
        return None
    return _CODEC_CONTAINER_EXTENSIONS.get(codec)


def _is_ffmpeg_arg_list(value) -> bool:
    """True if value is a list of strings (a valid ffmpeg argument list).

    The items become ffmpeg CLI arguments, so non-string elements would both
    fail at render time and break codec inference (a non-hashable element such
    as a nested list crashes the dict lookup in ``_extension_for_output_args``).
    """
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _load_user_ffmpeg_profiles() -> dict:
    """Load user-defined FFmpeg profiles from the gopro-overlay config dir.

    Reads ``<gopro_config_dir>/ffmpeg-profiles.json`` — the same file that
    gopro-dashboard.py uses — and returns a mapping of profile name → profile
    dict. Returns an empty dict when the file is missing, unreadable, or
    malformed (a warning is logged in the malformed case) so the built-in
    profiles always remain available.
    """
    from gopro_overlay.config import Config

    try:
        config_file = Config(settings.gopro_config_dir).maybe("ffmpeg-profiles.json")
    except (Exception, SystemExit) as exc:  # malformed JSON, permission errors, etc.
        logger.warning("Could not read user FFmpeg profiles from %s: %s", settings.gopro_config_dir, exc)
        return {}

    if not config_file.exists():
        return {}

    content = config_file.content
    if not isinstance(content, dict):
        logger.warning("Ignoring %s: expected a JSON object of profiles", config_file.location)
        return {}

    # Keep only well-formed entries. gopro-overlay requires "input" and "output"
    # to be lists of strings and, if present, "filter" to be a string (see
    # FFMPEGProfiles.load_profile_content); anything else would fail at render
    # time, so we don't surface it in the dropdown. The empty name is reserved
    # for the synthetic "Default" entry, so a profile keyed "" is skipped.
    return {
        name: profile
        for name, profile in content.items()
        if name
        and isinstance(profile, dict)
        and _is_ffmpeg_arg_list(profile.get("input"))
        and _is_ffmpeg_arg_list(profile.get("output"))
        and isinstance(profile.get("filter", ""), str)
    }


def _describe_user_profile(profile: dict) -> str:
    """Build a short, human-readable description for a user-defined profile."""
    codec = _vcodec_from_output_args(profile.get("output", []))
    if codec:
        return f"Custom profile: {codec}"
    return "Custom profile (user-defined)"


def get_output_extension_for_profile(ffmpeg_profile: str | None) -> str:
    """Return the appropriate file extension based on the FFmpeg profile.

    Some profiles require specific container formats:
    - PNG codec (built-in ``mov``) → .mov (QuickTime, for Final Cut Pro / DaVinci Resolve)
    - VP8/VP9 codec (built-in ``vp8``/``vp9``) → .webm
    - all others → .mp4

    User-defined profiles are honoured the same way: the container is inferred
    from their ``output`` ffmpeg args. A user profile overriding a built-in name
    takes precedence, matching gopro-dashboard.py's resolution order.
    """
    if not ffmpeg_profile:
        return ".mp4"

    from gopro_overlay.ffmpeg_profile import builtin_profiles

    # User-defined profiles win over built-ins with the same name (as in gopro-overlay).
    merged = {**builtin_profiles, **_load_user_ffmpeg_profiles()}
    profile = merged.get(ffmpeg_profile)
    if profile is not None:
        return _extension_for_output_args(profile.get("output", [])) or ".mp4"
    return ".mp4"


def get_available_ffmpeg_profiles() -> list[dict]:
    """Get available FFmpeg encoding profiles (built-in + user-defined)."""
    from gopro_overlay.ffmpeg_profile import builtin_profiles

    # Curated descriptions for the built-in profiles.
    profile_descriptions = {
        "nvgpu": "NVIDIA GPU acceleration (H.264, 25 Mbps)",
        "nnvgpu": "NVIDIA GPU with CUDA overlay (H.264, 25 Mbps)",
        "mov": "Lossless PNG codec (large files)",
        "vp9": "VP9 codec with alpha channel",
        "vp8": "VP8 codec with alpha channel",
        "mac_hevc": "macOS VideoToolbox HEVC (high quality)",
        "mac": "macOS VideoToolbox H.264 (high quality)",
        "qsv": "Intel QuickSync HEVC acceleration",
    }

    user_profiles = _load_user_ffmpeg_profiles()

    result = []

    # Add "default" option first
    result.append(
        {
            "name": "",
            "display_name": "Default",
            "description": "H.264, veryfast preset (balanced speed/quality)",
            "is_builtin": True,
        }
    )

    # Add builtin profiles, skipping any overridden by a user profile of the same
    # name (those are shown once in the user-defined section instead).
    for name in builtin_profiles:
        if name in user_profiles:
            continue
        description = profile_descriptions.get(name, f"{name} encoding profile")

        result.append(
            {
                "name": name,
                "display_name": _format_display_name(name),
                "description": description,
                "is_builtin": True,
            }
        )

    # Add user-defined profiles from <gopro_config_dir>/ffmpeg-profiles.json
    for name, profile in user_profiles.items():
        result.append(
            {
                "name": name,
                "display_name": _format_display_name(name),
                "description": _describe_user_profile(profile),
                "is_builtin": False,
            }
        )

    return result


def _fit_video_to_canvas(video_frame: Image.Image, canvas_width: int, canvas_height: int) -> Image.Image:
    """Fit video frame into canvas preserving aspect ratio (pillarbox/letterbox).

    If video aspect ratio differs from canvas, the video is centered
    with black bars on sides (pillarbox) or top/bottom (letterbox).
    """
    video_w, video_h = video_frame.size
    if video_w == canvas_width and video_h == canvas_height:
        return video_frame

    # Calculate scale to fit within canvas
    scale = min(canvas_width / video_w, canvas_height / video_h)
    new_w = int(video_w * scale)
    new_h = int(video_h * scale)

    # Resize video preserving aspect ratio
    resized = video_frame.resize((new_w, new_h), Image.Resampling.LANCZOS)

    # Create black canvas and paste centered
    canvas = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 255))
    offset_x = (canvas_width - new_w) // 2
    offset_y = (canvas_height - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y))

    return canvas


def _extract_video_frame(file_path: Path, time_ms: int, width: int, height: int) -> Image.Image | None:
    """Extract a frame from video at specified time."""
    from gopro_overlay.ffmpeg import FFMPEG
    from gopro_overlay.ffmpeg_gopro import FFMPEGGoPro
    from gopro_overlay.timeunits import timeunits

    try:
        ffmpeg = FFMPEG()
        ffmpeg_gopro = FFMPEGGoPro(ffmpeg)

        frame_bytes = ffmpeg_gopro.load_frame(file_path, timeunits(millis=time_ms))
        if frame_bytes:
            # Convert raw RGBA bytes to PIL Image
            frame = Image.frombytes("RGBA", (width, height), frame_bytes)
            return frame
    except Exception as e:
        logger.warning("Failed to extract video frame: %s", e)

    return None


def _extract_creation_time(file_path: Path) -> datetime.datetime | None:
    """Extract creation_time from video metadata via ffprobe.

    Returns a timezone-aware datetime or None if not found.
    """
    import json

    from gopro_overlay.ffmpeg import FFMPEG

    try:
        ffmpeg = FFMPEG()
        output = str(
            ffmpeg.ffprobe()
            .invoke(
                [
                    "-hide_banner",
                    "-print_format",
                    "json",
                    "-show_format",
                    str(file_path),
                ]
            )
            .stdout
        )
        data = json.loads(output)
        tags = data.get("format", {}).get("tags", {})
        creation_time_str = tags.get("creation_time")
        if creation_time_str:
            dt = parse_creation_time(creation_time_str)
            if dt is None:
                # Callers silently fall back to the file's ctime, so make this visible.
                logger.warning("Unparseable creation_time %r in %s", creation_time_str, file_path)
            return dt
    except Exception as e:
        logger.debug("Could not extract creation_time from %s: %s", file_path, e)

    return None


def _get_gps_time_range(gps_path: Path) -> tuple[float, float] | None:
    """Get (min_timestamp, max_timestamp) in UTC from a GPX or FIT file.

    Returns Unix timestamps or None if parsing fails.
    Uses load_external for reliable parsing (GPX/FIT always store UTC).

    Note: This re-parses the GPS file even though callers may load it again later
    for rendering. The extra parse adds ~50-200ms for typical FIT/GPX files (< 2MB),
    which is negligible vs. render times (minutes). Caching was considered but deferred
    as premature — revisit if profiling shows GPS parsing as a bottleneck.
    """
    try:
        from gopro_overlay.loading import load_external
        from gopro_overlay.units import units

        timeseries = load_external(gps_path, units)
        entries = timeseries.items()
        if len(entries) < 2:
            return None
        return (entries[0].dt.timestamp(), entries[-1].dt.timestamp())
    except (Exception, SystemExit) as e:
        logger.debug("Could not get GPS time range from %s: %s", gps_path, e)
        return None


def _is_valid_tz_offset(quarters: int) -> bool:
    """Check if offset (in 15-min quarters) corresponds to a real timezone.

    The `quarters` parameter is the correction to apply (negative of the
    camera's timezone). The camera timezone is therefore `-quarters`.
    """
    camera_tz = -quarters
    if camera_tz % 4 == 0:
        # Whole-hour: valid range is UTC-12 to UTC+14 (asymmetric)
        return -48 <= camera_tz <= 56
    return camera_tz in KNOWN_FRACTIONAL_TZ_QUARTERS


def _overlap_seconds(shifted_start: float, duration: float, gps_min: float, gps_max: float) -> float:
    """Compute overlap in seconds between shifted video interval and GPS range."""
    return max(0.0, min(shifted_start + duration, gps_max) - max(shifted_start, gps_min))


@dataclass
class CorrectionResult:
    """Result from _validate_creation_time with correction metadata."""

    time: datetime.datetime
    correction_type: str | None = None  # None, "system-tz", "exhaustive", or "mtime"
    tz_correction_hours: float | None = None  # set for "system-tz" and "exhaustive"
    suggested_offset_seconds: int | None = None  # only set when correction failed


def _get_system_tz_offset(reference_dt: datetime.datetime | None = None) -> datetime.timedelta:
    """Return the system's UTC offset that was in effect at `reference_dt`.

    When `reference_dt` is provided, uses Python's `astimezone()` to look up the
    historical offset for that specific moment — this correctly handles DST
    transitions, e.g., a video recorded in PST (UTC-8) but processed after the
    DST switch in PDT (UTC-7) gets the recording-date offset, not the runtime
    offset (Bug B from issue #9).

    When `reference_dt` is None, falls back to the current local offset.
    Mockable in tests.

    Caveat: when `reference_dt` is the corrupt local-as-UTC creation_time of an
    Insta360-style file, the date in `reference_dt` is correct but the hour is
    shifted by `|offset|`. For recordings made within `|offset|` hours after a
    DST switch, the astimezone() lookup may return the pre-switch offset
    (off-by-one-hour). This narrow window is left to the exhaustive cascade.
    """
    if reference_dt is None:
        reference_dt = datetime.datetime.now(tz=datetime.UTC)
    return reference_dt.astimezone().utcoffset()


def _find_overlap_candidates(ct_ts: float, duration: float, gps_min: float, gps_max: float) -> list[int]:
    """Find all valid TZ offsets (in seconds) where shifted video overlaps GPS range.

    Enumerates whole-hour offsets (UTC-12 to UTC+14) and known fractional offsets.
    Returns list of correction seconds (positive = shift forward in time).
    Skips offset=0 (as-is case is checked separately).
    """
    candidates = []
    # Whole-hour: camera_tz in [-48, 56] quarters (step 4)
    for camera_q in range(-48, 57, 4):
        if camera_q == 0:
            continue
        correction_sec = -camera_q * 900
        shifted = ct_ts + correction_sec
        if _overlap_seconds(shifted, duration, gps_min, gps_max) > 0:
            candidates.append(correction_sec)
    # Fractional offsets
    for camera_q in KNOWN_FRACTIONAL_TZ_QUARTERS:
        correction_sec = -camera_q * 900
        shifted = ct_ts + correction_sec
        if _overlap_seconds(shifted, duration, gps_min, gps_max) > 0:
            candidates.append(correction_sec)
    return candidates


def _best_guess_offset(ct_ts: float, duration: float, gps_min: float, gps_max: float) -> int:
    """Compute best-guess offset for Manual mode suggestion.

    Places video midpoint at GPS midpoint, rounded to nearest whole hour.
    Never used for auto-correction — only populates the Manual mode suggestion.
    """
    gps_mid = (gps_min + gps_max) / 2
    ct_mid = ct_ts + duration / 2
    diff_sec = gps_mid - ct_mid
    # Round to nearest whole hour
    return round(diff_sec / 3600) * 3600


def _validate_creation_time(
    file_path: Path,
    creation_time: datetime.datetime,
    video_duration_sec: float = 0.0,
    gps_path: Path | None = None,
) -> CorrectionResult:
    """Validate creation_time against GPS data and file mtime.

    Problem: The MP4 spec says creation_time should be UTC, and ffprobe always
    appends a 'Z' suffix. GoPro follows the spec correctly, but cameras like
    Insta360 (Go 3S, X4, etc.) write local time into creation_time. For example,
    a video recorded at 14:00 UTC+5:30 gets creation_time "2024-01-01T19:30:00Z"
    instead of "2024-01-01T14:00:00Z". This causes time sync failures with GPS
    data — the video appears to start hours away from the actual GPS track.

    Solution: When GPS data is available, cross-validate by checking if
    creation_time overlaps the GPS time range. If it doesn't but file mtime does,
    prefer mtime (which reflects real UTC from the filesystem).

    Note on mtime reliability: mtime is preserved when copying from SD card
    (drag-and-drop, cp) which is the primary workflow. However, mtime may be
    wrong if the file was downloaded from cloud storage (e.g. Insta360 app sync)
    or cloned from git — in those cases mtime reflects the download/checkout time.
    When neither creation_time nor mtime overlaps GPS, we fall back to creation_time
    which limits the blast radius of a corrupted mtime.

    Args:
        file_path: Path to the video file.
        creation_time: Extracted creation_time (may be wrong timezone).
        video_duration_sec: Video duration in seconds (0 = unknown, validation skipped).
        gps_path: Path to secondary GPS file (GPX/FIT) or None.

    Returns:
        CorrectionResult with validated datetime and correction metadata.
    """
    no_correction = CorrectionResult(time=creation_time)

    if gps_path is None or gps_path.suffix.lower() not in (".gpx", ".fit"):
        return no_correction

    if video_duration_sec <= 0:
        return no_correction

    gps_range = _get_gps_time_range(gps_path)
    if gps_range is None:
        return no_correction

    gps_min, gps_max = gps_range
    ct_ts = creation_time.timestamp()

    # Pre-compute both candidates upfront so we can detect ambiguity (Bug A from issue #9).
    # Bug A trigger: when GPS range is wide enough to contain BOTH the as-is creation_time
    # and the system-tz-shifted creation_time, Step 1 used to win greedily and silently
    # return the wrong answer for non-GoPro cameras (Insta360 local-as-UTC bug). We don't
    # change behavior here — Step 1 still wins — but we emit a warning so silent
    # miscorrections become discoverable in logs.
    system_tz = _get_system_tz_offset(creation_time)  # Bug B: use historical offset
    system_tz_seconds = int(system_tz.total_seconds())
    system_shifted = ct_ts + (-system_tz_seconds)  # negate: UTC-7 means +7h correction

    as_is_overlap = _overlap_seconds(ct_ts, video_duration_sec, gps_min, gps_max)
    sys_overlap = (
        _overlap_seconds(system_shifted, video_duration_sec, gps_min, gps_max) if system_tz_seconds != 0 else 0.0
    )

    if as_is_overlap > 0 and sys_overlap > 0:
        shifted_dt_for_log = datetime.datetime.fromtimestamp(system_shifted, tz=datetime.UTC)
        logger.warning(
            "Ambiguous time alignment for %s: both as-is (%s) and system-tz-shifted (%s) "
            "overlap GPS range. Using as-is. If sync looks wrong, switch to Manual offset mode. "
            "(issue #9)",
            file_path.name,
            creation_time.isoformat(),
            shifted_dt_for_log.isoformat(),
        )

    # Step 1: creation_time as-is overlaps GPS → no correction needed
    if as_is_overlap > 0:
        return no_correction

    # Step 2: system timezone correction
    if sys_overlap > 0:
        shifted_dt = datetime.datetime.fromtimestamp(system_shifted, tz=datetime.UTC)
        correction_hours = (-system_tz_seconds) / 3600
        logger.info(
            "System timezone correction: creation_time %s shifted by %+.1fh → %s",
            creation_time.isoformat(),
            correction_hours,
            shifted_dt.isoformat(),
        )
        return CorrectionResult(
            time=shifted_dt,
            correction_type="system-tz",
            tz_correction_hours=correction_hours,
        )

    # Step 3: exhaustive search over all valid TZ offsets
    candidates = _find_overlap_candidates(ct_ts, video_duration_sec, gps_min, gps_max)
    system_correction_sec = -system_tz_seconds

    if len(candidates) == 1:
        offset_sec = candidates[0]
        shifted_ts = ct_ts + offset_sec
        shifted_dt = datetime.datetime.fromtimestamp(shifted_ts, tz=datetime.UTC)
        correction_hours = offset_sec / 3600
        logger.info(
            "Exhaustive TZ search: creation_time %s shifted by %+.1fh → %s",
            creation_time.isoformat(),
            correction_hours,
            shifted_dt.isoformat(),
        )
        return CorrectionResult(
            time=shifted_dt,
            correction_type="exhaustive",
            tz_correction_hours=correction_hours,
        )
    elif len(candidates) > 1 and system_correction_sec in candidates:
        shifted_dt = datetime.datetime.fromtimestamp(system_shifted, tz=datetime.UTC)
        correction_hours = system_correction_sec / 3600
        logger.info(
            "Multiple TZ candidates found, using system timezone: %s shifted by %+.1fh → %s",
            creation_time.isoformat(),
            correction_hours,
            shifted_dt.isoformat(),
        )
        return CorrectionResult(
            time=shifted_dt,
            correction_type="system-tz",
            tz_correction_hours=correction_hours,
        )
    # len > 1 but system TZ not among them, or len == 0 → fall through

    # Step 4: mtime as-is (last resort, no TZ shifting)
    try:
        mtime_ts = os.stat(file_path).st_mtime
    except OSError:
        mtime_ts = None

    if mtime_ts is not None:
        mtime_start_overlaps = _overlap_seconds(mtime_ts, video_duration_sec, gps_min, gps_max) > 0
        mtime_end_overlaps = _overlap_seconds(mtime_ts - video_duration_sec, video_duration_sec, gps_min, gps_max) > 0

        if mtime_start_overlaps or mtime_end_overlaps:
            mtime_dt = datetime.datetime.fromtimestamp(mtime_ts, tz=datetime.UTC)
            if mtime_end_overlaps and not mtime_start_overlaps:
                mtime_dt = mtime_dt - datetime.timedelta(seconds=video_duration_sec)
            logger.warning(
                "Using file mtime as last resort: creation_time %s → mtime %s",
                creation_time.isoformat(),
                mtime_dt.isoformat(),
            )
            return CorrectionResult(time=mtime_dt, correction_type="mtime")

    # Step 5: complete failure — populate best-guess for Manual mode
    suggested = _best_guess_offset(ct_ts, video_duration_sec, gps_min, gps_max)
    logger.warning(
        "Timezone auto-correction failed for %s. Suggested manual offset: %+ds",
        creation_time.isoformat(),
        suggested,
    )
    return CorrectionResult(
        time=creation_time,
        correction_type=None,
        suggested_offset_seconds=suggested,
    )


def _resolve_time_alignment(
    file_path: Path,
    video_time_alignment: str | None,
    ffmpeg_gopro,
    time_offset_seconds: int = 0,
    gpx_path: Path | None = None,
):
    """Resolve video start_date and duration for GPX time alignment.

    Modes:
    - "auto": extract creation_time from video metadata (ffprobe),
      fallback to st_ctime. Returns (start_date, duration, source).
    - "gpx-timestamps": no alignment, GPX used as-is.
      Returns (None, None, None).
    - "manual": auto-detected time + offset shift.
      Returns (start_date + offset, duration, source).

    When gpx_path is provided, cross-validates creation_time against GPS data
    to detect cameras that store local time as UTC (e.g. Insta360).

    Returns (start_date, duration, source) where source is
    "media-created", "system-tz", "exhaustive", "mtime", "file-created", "failed", or None.
    """
    if not video_time_alignment or video_time_alignment == "gpx-timestamps":
        return None, None, None

    recording = ffmpeg_gopro.find_recording(file_path)
    duration = recording.video.duration
    duration_sec = duration.millis() / 1000.0

    creation_time = _extract_creation_time(file_path)
    if creation_time is not None:
        result = _validate_creation_time(file_path, creation_time, duration_sec, gpx_path)
        start_date = result.time
        if result.correction_type is not None:
            source = result.correction_type  # "system-tz", "exhaustive", or "mtime"
        elif result.suggested_offset_seconds is not None:
            source = "failed"
        else:
            source = "media-created"
    else:
        from gopro_overlay.ffmpeg_gopro import filestat

        fstat = filestat(file_path)
        start_date = fstat.ctime
        source = "file-created"

    if video_time_alignment == "manual" and time_offset_seconds:
        start_date = start_date + datetime.timedelta(seconds=time_offset_seconds)

    return start_date, duration, source


def _align_timezone(start_date, timeseries):
    """Align start_date timezone with the timeseries data.

    SRT timeseries produces naive datetimes in the drone's local time,
    while start_date from video metadata is UTC-aware. Simply stripping
    tzinfo would leave a multi-hour gap (e.g. UTC 07:21 vs local 10:21).

    Instead, estimate the UTC offset by comparing start_date with the
    timeseries midpoint and round to the nearest 15-minute timezone
    boundary, then convert start_date to the local time domain.
    """
    if start_date is None or len(timeseries) == 0:
        return start_date
    if start_date.tzinfo is not None and timeseries.min.tzinfo is None:
        # start_date is UTC-aware, timeseries is naive local time.
        # Estimate the local timezone offset from the data.
        start_naive_utc = start_date.replace(tzinfo=None)
        ts_mid = timeseries.min + (timeseries.max - timeseries.min) / 2
        diff_seconds = (ts_mid - start_naive_utc).total_seconds()
        # Round to nearest 15 minutes (handles UTC+5:30, UTC+5:45, etc.)
        quarter_hours = round(diff_seconds / 900)
        tz_offset = datetime.timedelta(seconds=quarter_hours * 900)
        return start_naive_utc + tz_offset
    if start_date.tzinfo is None and timeseries.min.tzinfo is not None:
        return start_date.replace(tzinfo=timeseries.min.tzinfo)
    return start_date


def _apply_timeseries_processing(timeseries):
    """Apply post-processing to compute calculated metrics (speed, distance, etc.).

    External GPX/FIT files only contain raw GPS points. This runs the same
    processing pipeline as gopro-dashboard.py to derive cspeed, dist, codo, etc.

    Must be called on the full Timeseries BEFORE timeseries_to_framemeta() so that
    cumulative metrics like codo reflect the absolute distance from the track start,
    not relative to the video segment.
    """
    timeseries.process_deltas(timeseries_process.calculate_speeds(), skip=1)
    timeseries.process(timeseries_process.calculate_odo())


def _load_external_timeseries(filepath: Path, units):
    """Load telemetry from GPX, FIT, or SRT file into a Timeseries.

    Automatically thins high-frequency data (e.g. DJI SRT at 30fps)
    to DEFAULT_GPS_TARGET_HZ (1 Hz) for optimal rendering performance.
    """
    target_hz = DEFAULT_GPS_TARGET_HZ

    if filepath.suffix.lower() == ".srt":
        from gpstitch.services.srt_parser import (
            calc_sample_rate,
            estimate_srt_fps,
            load_srt_timeseries,
            parse_srt,
        )

        points = parse_srt(filepath)
        source_hz = estimate_srt_fps(filepath, points=points)
        sample_rate = calc_sample_rate(source_hz, target_hz)

        return load_srt_timeseries(filepath, units, sample_rate, points=points)

    from gopro_overlay.loading import load_external

    timeseries = load_external(filepath, units)
    return _thin_timeseries(timeseries, target_hz)


def _thin_timeseries(timeseries, target_hz: int):
    """Thin a Timeseries to approximately target_hz points per second.

    Uses uniform time-based sampling. If source data is already at or below
    the target rate, returns unchanged.
    """
    entries = timeseries.items()
    if len(entries) < 2:
        return timeseries

    # Estimate source rate from timestamps
    total_seconds = (entries[-1].dt - entries[0].dt).total_seconds()
    if total_seconds <= 0:
        return timeseries

    source_hz = len(entries) / total_seconds
    if source_hz <= target_hz * 1.5:  # Allow some tolerance
        return timeseries

    # Calculate step and sample
    step = max(1, round(source_hz / target_hz))
    sampled = entries[::step]

    new_ts = type(timeseries)()
    new_ts.add(*sampled)
    return new_ts


def _load_dji_meta_for_preview(file_path: Path, units):
    """Load GPS timeseries from embedded DJI meta stream for preview rendering.

    Detects DJI meta stream, extracts GPS points, thins to target Hz, and
    returns a processed Timeseries ready for framemeta conversion.

    Args:
        file_path: Path to the video file with DJI meta stream
        units: gopro_overlay units module

    Returns:
        Timeseries with GPS data and calculated speeds/odometer

    Raises:
        ValueError: If no DJI meta stream or GPS data found
    """
    from gpstitch.services.dji_meta_parser import (
        parse_dji_meta_file,
    )
    from gpstitch.services.srt_parser import calc_sample_rate

    target_hz = DEFAULT_GPS_TARGET_HZ

    points = parse_dji_meta_file(file_path)
    if not points:
        raise ValueError(f"No valid GPS data found in DJI meta stream: {file_path}")

    # Estimate source rate from timestamps
    if len(points) > 1:
        duration_s = (points[-1].timestamp - points[0].timestamp).total_seconds()
        if duration_s > 0:
            source_hz = len(points) / duration_s
            sample_rate = calc_sample_rate(source_hz, target_hz)
        else:
            sample_rate = 1
    else:
        sample_rate = 1

    from gpstitch.services.dji_meta_parser import dji_meta_to_timeseries

    timeseries = dji_meta_to_timeseries(points, units, sample_rate)
    _apply_timeseries_processing(timeseries)
    return timeseries


def _load_novatek_for_preview(file_path: Path, units):
    """Load GPS timeseries from embedded Novatek freeGPS blocks for preview.

    Args:
        file_path: Path to the dashcam video with freeGPS blocks
        units: gopro_overlay units module

    Returns:
        Timeseries with GPS data and calculated speeds/odometer

    Raises:
        ValueError: If no usable freeGPS telemetry is found
    """
    from gpstitch.services.novatek_parser import novatek_to_timeseries, parse_novatek_gps_file
    from gpstitch.services.srt_parser import calc_sample_rate

    points = parse_novatek_gps_file(file_path)
    if not points:
        raise ValueError(f"No valid GPS data found in Novatek freeGPS blocks: {file_path}")

    # Novatek cameras log at ~1 Hz already, so this is usually a no-op.
    sample_rate = 1
    if len(points) > 1:
        duration_s = (points[-1].timestamp - points[0].timestamp).total_seconds()
        if duration_s > 0:
            sample_rate = calc_sample_rate(len(points) / duration_s, DEFAULT_GPS_TARGET_HZ)

    timeseries = novatek_to_timeseries(points, units, sample_rate)
    _apply_timeseries_processing(timeseries)
    return timeseries


def _resolve_novatek_start_date(file_path: Path, ffmpeg_gopro, video_time_alignment=None, time_offset_seconds=None):
    """Resolve video start_date from Novatek freeGPS timestamps.

    The blocks are written alongside the frames, so the first one's timestamp is
    the video start. Falls back to _resolve_time_alignment if parsing fails.
    """
    try:
        from gpstitch.services.novatek_parser import parse_novatek_gps_file

        points = parse_novatek_gps_file(file_path)
        if points:
            recording = ffmpeg_gopro.find_recording(file_path)
            start_date = points[0].timestamp
            if video_time_alignment == "manual" and time_offset_seconds:
                start_date = start_date + datetime.timedelta(seconds=time_offset_seconds)
            return start_date, recording.video.duration
    except Exception:
        logger.debug("Could not resolve start date from Novatek GPS for %s", file_path)

    start_date, duration, _source = _resolve_time_alignment(
        file_path, video_time_alignment, ffmpeg_gopro, time_offset_seconds
    )
    return start_date, duration


def _resolve_dji_meta_start_date(file_path: Path, ffmpeg_gopro, video_time_alignment=None, time_offset_seconds=None):
    """Resolve video start_date from DJI meta GPS timestamps.

    Uses the first GPS point's timestamp, adjusted for any GPS lock delay
    (frame offset). This keeps preview and render aligned on the same source.

    Returns (start_date, duration) or falls back to _resolve_time_alignment
    if DJI meta parsing fails.
    """
    try:
        from gpstitch.services.dji_meta_parser import parse_dji_meta_file

        points = parse_dji_meta_file(file_path)
        if points:
            recording = ffmpeg_gopro.find_recording(file_path)
            duration = recording.video.duration

            first_ts = points[0].timestamp
            # Account for GPS lock delay: subtract frame offset / fps
            frame_idx = points[0].frame_idx
            if frame_idx > 0:
                fps = recording.video.frame_rate()
                if fps and fps > 0:
                    first_ts = first_ts - datetime.timedelta(seconds=frame_idx / fps)

            start_date = first_ts
            if video_time_alignment == "manual" and time_offset_seconds:
                start_date = start_date + datetime.timedelta(seconds=time_offset_seconds)
            return start_date, duration
    except Exception:
        pass

    # Fallback to standard resolution
    start_date, duration, _source = _resolve_time_alignment(
        file_path, video_time_alignment, ffmpeg_gopro, time_offset_seconds
    )
    return start_date, duration


def calculate_odo_offset(gpx_path: Path, video_start_time: datetime.datetime) -> float:
    """Calculate the odometer offset for a video within a shared GPX track.

    Loads the full GPX timeseries, computes cumulative odometer (codo),
    and returns the codo value at the given video_start_time.

    Args:
        gpx_path: Path to the GPX file.
        video_start_time: The start time of the video (timezone-aware).

    Returns:
        Odometer offset in meters (float).
    """
    from gopro_overlay.units import units

    timeseries = _load_external_timeseries(gpx_path, units)
    _apply_timeseries_processing(timeseries)

    entries = timeseries.items()
    if not entries:
        return 0.0

    # Align timezone awareness between video_start_time and timeseries
    ts_min = entries[0].dt
    if video_start_time.tzinfo is not None and ts_min.tzinfo is None:
        video_start_time = video_start_time.replace(tzinfo=None)
    elif video_start_time.tzinfo is None and ts_min.tzinfo is not None:
        video_start_time = video_start_time.replace(tzinfo=ts_min.tzinfo)

    # If video starts before the track, offset is 0
    if video_start_time <= entries[0].dt:
        return 0.0

    # If video starts after the track ends, return the final codo
    if video_start_time >= entries[-1].dt:
        last_codo = entries[-1].codo
        return float(last_codo.magnitude) if last_codo is not None else 0.0

    # Find the closest entry at or before video_start_time
    best_entry = entries[0]
    for entry in entries:
        if entry.dt <= video_start_time:
            best_entry = entry
        else:
            break

    codo = best_entry.codo
    return float(codo.magnitude) if codo is not None else 0.0


def _load_video_framemeta(
    file_path: Path,
    gpx_path: Path | None,
    video_time_alignment: str | None,
    time_offset_seconds: int,
    gps_dop_max: float,
    gps_speed_max: float,
):
    """Build the GPS framemeta for a video preview.

    Precedence matches the render path (which uses ``--use-gpx-only --gpx`` when
    an external file is present): if an external GPX/FIT/SRT file is provided,
    use it; otherwise use the video's embedded GoPro GPS, falling back to DJI
    Action embedded GPS.

    issue #18: previously the embedded GoPro GPS was always tried first and the
    external file was only consulted when the embedded load failed — so a GoPro
    video with embedded GPS would ignore a user-supplied GPX/FIT in the preview.
    """
    from gopro_overlay.ffmpeg import FFMPEG
    from gopro_overlay.ffmpeg_gopro import FFMPEGGoPro
    from gopro_overlay.framemeta_gpx import timeseries_to_framemeta
    from gopro_overlay.gpmd_filters import standard as gps_filter_standard
    from gopro_overlay.loading import GoproLoader
    from gopro_overlay.units import units

    ffmpeg_gopro = FFMPEGGoPro(FFMPEG())

    if gpx_path and gpx_path.suffix.lower() == ".srt":
        from gpstitch.services.srt_parser import (
            calc_sample_rate,
            estimate_srt_fps,
            load_srt_timeseries,
            parse_srt,
            resolve_srt_video_alignment,
        )

        points = parse_srt(gpx_path)
        sample_rate = calc_sample_rate(estimate_srt_fps(gpx_path, points=points), DEFAULT_GPS_TARGET_HZ)
        timeseries = load_srt_timeseries(gpx_path, units, sample_rate, points=points)
        _apply_timeseries_processing(timeseries)
        try:
            duration = ffmpeg_gopro.find_recording(file_path).video.duration
            duration_sec = duration.millis() / 1000.0
        except (Exception, SystemExit) as e:
            # Duration is optional here; upstream can fail on incomplete probe data.
            logger.debug("Could not probe duration for SRT preview: %s", e)
        else:
            alignment = resolve_srt_video_alignment(file_path, points, duration_sec)
            if alignment is not None:
                start, local_offset = alignment
                start_local = start.replace(tzinfo=None) + local_offset
                frames = timeseries_to_framemeta(timeseries, units, start_date=start_local, duration=duration)
                if frames:
                    return frames

        # No usable absolute window, or it dropped every downsampled point.
        # Cue positions still anchor the track to the start of the video.
        first = min(points, key=lambda point: point.dt)
        start_local = first.dt - first.cue_start if first.cue_start is not None else None
        return timeseries_to_framemeta(timeseries, units, start_date=start_local)

    if gpx_path:
        # External GPS explicitly provided — prefer it over the video's embedded GPS.
        timeseries = _load_external_timeseries(gpx_path, units)
        _apply_timeseries_processing(timeseries)
        start_date, duration, _source = _resolve_time_alignment(
            file_path,
            video_time_alignment,
            ffmpeg_gopro,
            time_offset_seconds,
            gpx_path=gpx_path,
        )
        start_date = _align_timezone(start_date, timeseries)
        return timeseries_to_framemeta(timeseries, units, start_date=start_date, duration=duration)

    gps_filter = gps_filter_standard(
        dop_max=gps_dop_max,
        speed_max=units.Quantity(gps_speed_max, units.kph),
    )
    loader = GoproLoader(ffmpeg_gopro, units, gps_lock_filter=gps_filter)
    try:
        return loader.load(file_path).framemeta
    except (OSError, TypeError, ValueError) as e:
        # Fall back to DJI Action embedded GPS (DJI meta stream).
        from gpstitch.services.dji_meta_parser import detect_dji_meta_stream

        if detect_dji_meta_stream(file_path) is not None:
            timeseries = _load_dji_meta_for_preview(file_path, units)
            start_date, duration = _resolve_dji_meta_start_date(
                file_path, ffmpeg_gopro, video_time_alignment, time_offset_seconds
            )
            start_date = _align_timezone(start_date, timeseries)
            return timeseries_to_framemeta(timeseries, units, start_date=start_date, duration=duration)

        # Fall back to Novatek freeGPS blocks (Viofo and other dashcams).
        from gpstitch.services.novatek_parser import detect_novatek_gps

        if detect_novatek_gps(file_path):
            timeseries = _load_novatek_for_preview(file_path, units)
            start_date, duration = _resolve_novatek_start_date(
                file_path, ffmpeg_gopro, video_time_alignment, time_offset_seconds
            )
            start_date = _align_timezone(start_date, timeseries)
            return timeseries_to_framemeta(timeseries, units, start_date=start_date, duration=duration)

        raise ValueError(f"Could not load GPS data from video: {e}. Try adding a GPX/FIT file.") from e


def render_preview(
    file_path: Path,
    layout: str,
    frame_time_ms: int,
    units_speed: str = DEFAULT_UNITS_SPEED,
    units_altitude: str = DEFAULT_UNITS_ALTITUDE,
    units_distance: str = DEFAULT_UNITS_DISTANCE,
    units_temperature: str = DEFAULT_UNITS_TEMPERATURE,
    map_style: str | None = None,
    gps_dop_max: float = DEFAULT_GPS_DOP_MAX,
    gps_speed_max: float = DEFAULT_GPS_SPEED_MAX,
    gpx_path: Path | None = None,
    video_time_alignment: str | None = None,
    time_offset_seconds: int = 0,
    font: str | None = None,
    font_index: int = 0,
    exclude: list[str] | None = None,
) -> tuple[bytes, int, int]:
    """Render a preview image for the given file and settings.

    Returns tuple of (png_bytes, width, height).
    """
    from gopro_overlay.ffmpeg import FFMPEG
    from gopro_overlay.ffmpeg_gopro import FFMPEGGoPro
    from gopro_overlay.framemeta_gpx import timeseries_to_framemeta
    from gopro_overlay.geo import MapRenderer, MapStyler
    from gopro_overlay.layout import Overlay
    from gopro_overlay.layout_xml import Converters, layout_from_xml, load_xml_layout
    from gopro_overlay.privacy import NoPrivacyZone
    from gopro_overlay.timeunits import timeunits
    from gopro_overlay.units import units

    # Check if layout requires cairo
    if _layout_requires_cairo(layout) and not is_pycairo_available():
        raise ValueError(PYCAIRO_INSTALL_HINT)

    suffix = file_path.suffix.lower()

    # Set up converters with specified units
    converters = Converters(
        speed_unit=units_speed,
        distance_unit=units_distance,
        altitude_unit=units_altitude,
        temperature_unit=units_temperature,
    )

    # Load the layout XML
    layout_xml = load_xml_layout(_resolve_layout_path(layout))

    # Get layout dimensions
    layout_info = None
    for info in get_available_layouts():
        if info.name == layout:
            layout_info = info
            break

    if layout_info is None:
        layout_info = get_available_layouts()[0]

    # Try to extract video frame as background (for video files)
    background = None
    if suffix in (".mp4", ".mov"):
        try:
            from gpstitch.services.metadata import get_display_dimensions, get_video_rotation

            # Get display dimensions accounting for rotation
            ffmpeg = FFMPEG()
            ffmpeg_gopro = FFMPEGGoPro(ffmpeg)
            recording = ffmpeg_gopro.find_recording(file_path)
            rotation = get_video_rotation(file_path)
            video_width, video_height = get_display_dimensions(
                recording.video.dimension.x, recording.video.dimension.y, rotation
            )

            background = _extract_video_frame(file_path, frame_time_ms, video_width, video_height)
            if background and background.size != (layout_info.width, layout_info.height):
                background = _fit_video_to_canvas(background, layout_info.width, layout_info.height)
        except Exception as e:
            logger.warning("Failed to extract video frame for preview: %s", e)

    # Create base image - use video frame or black background
    image = (
        background.convert("RGBA")
        if background
        else Image.new("RGBA", (layout_info.width, layout_info.height), (0, 0, 0, 255))
    )

    # Set up map renderer with cache
    cache_dir = Path(tempfile.gettempdir()) / "gpstitch_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    style = map_style or "osm"
    styler = MapStyler()

    with MapRenderer(cache_dir, styler).open(style) as renderer:
        # Load font with fallback
        overlay_font = _load_font_with_fallback(font, font_index)

        # Privacy zone
        privacy = NoPrivacyZone()

        if suffix in (".mp4", ".mov"):
            framemeta = _load_video_framemeta(
                file_path,
                gpx_path,
                video_time_alignment,
                time_offset_seconds,
                gps_dop_max,
                gps_speed_max,
            )
        else:
            # Load GPX, FIT, or SRT file
            timeseries = _load_external_timeseries(file_path, units)
            _apply_timeseries_processing(timeseries)
            framemeta = timeseries_to_framemeta(timeseries, units)

        excluded_set = set(normalize_exclude_list(exclude))
        include_widget = (lambda n: n not in excluded_set) if excluded_set else (lambda n: True)

        # Parse the layout XML
        create_widgets = layout_from_xml(
            layout_xml,
            renderer=renderer,
            framemeta=framemeta,
            font=overlay_font,
            privacy=privacy,
            include=include_widget,
            converters=converters,
        )

        # Create overlay
        overlay = Overlay(framemeta, create_widgets)

        # Draw at specified time
        pts = timeunits(millis=frame_time_ms)
        image = overlay.draw(pts, image)

    # Convert to PNG bytes
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    png_bytes = buffer.getvalue()

    return png_bytes, layout_info.width, layout_info.height


def image_to_base64(png_bytes: bytes) -> str:
    """Convert PNG bytes to base64 string."""
    return base64.b64encode(png_bytes).decode("utf-8")


async def render_preview_from_layout(
    layout,
    file_path: Path | None = None,
    frame_time_ms: int = 0,
    units_speed: str = DEFAULT_UNITS_SPEED,
    units_altitude: str = DEFAULT_UNITS_ALTITUDE,
    units_distance: str = DEFAULT_UNITS_DISTANCE,
    units_temperature: str = DEFAULT_UNITS_TEMPERATURE,
    map_style: str | None = None,
    gps_dop_max: float = DEFAULT_GPS_DOP_MAX,
    gps_speed_max: float = DEFAULT_GPS_SPEED_MAX,
    gpx_path: Path | None = None,
    video_time_alignment: str | None = None,
    time_offset_seconds: int = 0,
    font: str | None = None,
    font_index: int = 0,
) -> dict:
    """
    Render preview from an editor layout.

    Args:
        layout: EditorLayout object with widgets
        file_path: Optional path to uploaded video/gpx/fit file
        frame_time_ms: Time in milliseconds for the preview frame
        units_speed: Speed unit (kph, mph, knots, pace)
        units_altitude: Altitude unit (metre, foot)
        units_distance: Distance unit (km, mile)
        units_temperature: Temperature unit (degC, degF)
        map_style: Map style to use
        font: Font file path; None auto-detects
        font_index: Face index within a .ttc font collection

    Returns:
        Dict with image_base64, width, height
    """
    from gpstitch.services.xml_converter import xml_converter

    # Convert layout to XML
    xml_content = xml_converter.layout_to_xml(layout)

    # Check if layout contains cairo widgets
    if "cairo" in xml_content.lower() and not is_pycairo_available():
        raise ValueError(PYCAIRO_INSTALL_HINT)

    width = layout.canvas.width
    height = layout.canvas.height

    # If we have an uploaded file, try to render with actual data
    if file_path and file_path.exists():
        # Run in separate thread to avoid asyncio conflicts with geotiler
        loop = asyncio.get_running_loop()
        png_bytes, _, _ = await loop.run_in_executor(
            _executor,
            lambda: _render_layout_with_data(
                xml_content,
                file_path,
                frame_time_ms,
                width,
                height,
                units_speed,
                units_altitude,
                units_distance,
                units_temperature,
                map_style,
                gps_dop_max,
                gps_speed_max,
                gpx_path,
                video_time_alignment,
                time_offset_seconds,
                font=font,
                font_index=font_index,
            ),
        )
        return {
            "image_base64": image_to_base64(png_bytes),
            "width": width,
            "height": height,
            "frame_time_ms": frame_time_ms,
        }

    # No file uploaded - render placeholder preview
    png_bytes = _render_layout_placeholder(xml_content, width, height)

    return {
        "image_base64": image_to_base64(png_bytes),
        "width": width,
        "height": height,
        "frame_time_ms": frame_time_ms,
    }


def _render_layout_with_data(
    xml_content: str,
    file_path: Path,
    frame_time_ms: int,
    width: int,
    height: int,
    units_speed: str = DEFAULT_UNITS_SPEED,
    units_altitude: str = DEFAULT_UNITS_ALTITUDE,
    units_distance: str = DEFAULT_UNITS_DISTANCE,
    units_temperature: str = DEFAULT_UNITS_TEMPERATURE,
    map_style: str | None = None,
    gps_dop_max: float = DEFAULT_GPS_DOP_MAX,
    gps_speed_max: float = DEFAULT_GPS_SPEED_MAX,
    gpx_path: Path | None = None,
    video_time_alignment: str | None = None,
    time_offset_seconds: int = 0,
    font: str | None = None,
    font_index: int = 0,
) -> tuple[bytes, int, int]:
    """Render layout XML with actual data from file."""
    from gopro_overlay.ffmpeg import FFMPEG
    from gopro_overlay.ffmpeg_gopro import FFMPEGGoPro
    from gopro_overlay.framemeta_gpx import timeseries_to_framemeta
    from gopro_overlay.geo import MapRenderer, MapStyler
    from gopro_overlay.layout import Overlay
    from gopro_overlay.layout_xml import Converters, layout_from_xml
    from gopro_overlay.privacy import NoPrivacyZone
    from gopro_overlay.timeunits import timeunits
    from gopro_overlay.units import units

    suffix = file_path.suffix.lower()

    converters = Converters(
        speed_unit=units_speed,
        distance_unit=units_distance,
        altitude_unit=units_altitude,
        temperature_unit=units_temperature,
    )

    # Try to extract video frame as background (for MP4 files)
    background = None
    if suffix in (".mp4", ".mov"):
        try:
            from gpstitch.services.metadata import get_display_dimensions, get_video_rotation

            ffmpeg = FFMPEG()
            ffmpeg_gopro = FFMPEGGoPro(ffmpeg)
            recording = ffmpeg_gopro.find_recording(file_path)
            rotation = get_video_rotation(file_path)
            video_width, video_height = get_display_dimensions(
                recording.video.dimension.x, recording.video.dimension.y, rotation
            )

            background = _extract_video_frame(file_path, frame_time_ms, video_width, video_height)
            if background and background.size != (width, height):
                background = _fit_video_to_canvas(background, width, height)
        except Exception as e:
            logger.warning("Failed to extract video frame for editor preview: %s", e)

    # Create base image - use video frame or black background
    image = background.convert("RGBA") if background else Image.new("RGBA", (width, height), (0, 0, 0, 255))

    # Set up map renderer
    cache_dir = Path(tempfile.gettempdir()) / "gpstitch_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    styler = MapStyler()
    style = map_style or "osm"

    with MapRenderer(cache_dir, styler).open(style) as renderer:
        overlay_font = _load_font_with_fallback(font, font_index)
        privacy = NoPrivacyZone()

        if suffix in (".mp4", ".mov"):
            framemeta = _load_video_framemeta(
                file_path,
                gpx_path,
                video_time_alignment,
                time_offset_seconds,
                gps_dop_max,
                gps_speed_max,
            )
        else:
            timeseries = _load_external_timeseries(file_path, units)
            _apply_timeseries_processing(timeseries)
            framemeta = timeseries_to_framemeta(timeseries, units)

        create_widgets = layout_from_xml(
            xml_content,
            renderer=renderer,
            framemeta=framemeta,
            font=overlay_font,
            privacy=privacy,
            converters=converters,
        )

        overlay = Overlay(framemeta, create_widgets)
        pts = timeunits(millis=frame_time_ms)
        image = overlay.draw(pts, image)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue(), width, height


def _render_layout_placeholder(xml_content: str, width: int, height: int) -> bytes:
    """Render a placeholder preview showing widget positions."""
    from PIL import ImageDraw

    # Create dark background
    image = Image.new("RGBA", (width, height), (26, 26, 46, 255))
    draw = ImageDraw.Draw(image)

    # Draw grid
    grid_color = (50, 50, 80, 100)
    grid_size = 50
    for x in range(0, width, grid_size):
        draw.line([(x, 0), (x, height)], fill=grid_color, width=1)
    for y in range(0, height, grid_size):
        draw.line([(0, y), (width, y)], fill=grid_color, width=1)

    # Draw center guides
    guide_color = (100, 100, 150, 100)
    draw.line([(width // 2, 0), (width // 2, height)], fill=guide_color, width=1)
    draw.line([(0, height // 2), (width, height // 2)], fill=guide_color, width=1)

    # Add text overlay
    try:
        font = _load_font_with_fallback()
        text = "Upload a file to see actual preview"
        bbox = draw.textbbox((0, 0), text, font=font)
        text_width = bbox[2] - bbox[0]
        text_height = bbox[3] - bbox[1]
        x = (width - text_width) // 2
        y = (height - text_height) // 2
        draw.text((x, y), text, fill=(150, 150, 150, 200), font=font)
    except Exception:
        pass

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _convert_srt_to_gpx(srt_path: Path, tz_offset: timedelta | None = None) -> str:
    """Convert an SRT file to GPX, parsing once and reusing points.

    Uses a unique temp file path to avoid race conditions in concurrent renders.

    Returns:
        Path string to the generated GPX file
    """
    import uuid

    from gpstitch.services.srt_parser import (
        calc_sample_rate,
        estimate_srt_fps,
        parse_srt,
        srt_to_gpx_file,
    )

    points = parse_srt(srt_path)
    source_hz = estimate_srt_fps(srt_path, points=points)
    sample_rate = calc_sample_rate(source_hz, DEFAULT_GPS_TARGET_HZ)

    gpx_output = Path(tempfile.gettempdir()) / f"gpstitch_srt_{srt_path.stem}_{uuid.uuid4().hex[:8]}.gpx"
    srt_to_gpx_file(srt_path, gpx_output, sample_rate, tz_offset=tz_offset, points=points)
    return str(gpx_output)


def _convert_dji_meta_to_gpx(video_path: Path) -> str:
    """Convert DJI meta GPS stream to GPX for CLI compatibility.

    Uses a unique temp file path to avoid race conditions in concurrent renders.

    Returns:
        Path string to the generated GPX file
    """
    import uuid

    from gpstitch.services.dji_meta_parser import (
        dji_meta_to_gpx_file,
        parse_dji_meta_file,
    )
    from gpstitch.services.srt_parser import calc_sample_rate

    points = parse_dji_meta_file(video_path)
    # DJI Action typically records at 25fps; thin to ~1Hz
    source_hz = (
        len(points) / max((points[-1].timestamp - points[0].timestamp).total_seconds(), 1) if len(points) > 1 else 25.0
    )
    sample_rate = calc_sample_rate(source_hz, DEFAULT_GPS_TARGET_HZ)

    gpx_output = Path(tempfile.gettempdir()) / f"gpstitch_djimeta_{video_path.stem}_{uuid.uuid4().hex[:8]}.gpx"
    dji_meta_to_gpx_file(video_path, gpx_output, sample_rate, points=points)
    return str(gpx_output)


def _convert_novatek_to_gpx(video_path: Path) -> str:
    """Convert embedded Novatek freeGPS telemetry to a temporary GPX file.

    gopro-dashboard.py only accepts GPX/FIT, so the render path hands it one.
    Uses a unique temp file path to avoid race conditions in concurrent renders.

    Returns:
        Path string to the generated GPX file
    """
    import uuid

    from gpstitch.services.novatek_parser import novatek_to_gpx_file, parse_novatek_gps_file
    from gpstitch.services.srt_parser import calc_sample_rate

    points = parse_novatek_gps_file(video_path)
    # Novatek cameras log at ~1 Hz already, so this is usually a no-op.
    source_hz = (
        len(points) / max((points[-1].timestamp - points[0].timestamp).total_seconds(), 1) if len(points) > 1 else 1.0
    )
    sample_rate = calc_sample_rate(source_hz, DEFAULT_GPS_TARGET_HZ)

    gpx_output = Path(tempfile.gettempdir()) / f"gpstitch_novatek_{video_path.stem}_{uuid.uuid4().hex[:8]}.gpx"
    novatek_to_gpx_file(video_path, gpx_output, sample_rate, points=points)
    return str(gpx_output)


def _resolve_smooth_overlay_fps(primary) -> float | None:
    """Overlay frame rate for smooth animation, or None if it cannot be determined.

    Overlay-only renders (GPX/FIT/SRT without video) are encoded at 30 FPS by
    gopro-dashboard, so they are drawn at that rate. Videos use their own frame
    rate, capped at MAX_SMOOTH_OVERLAY_FPS.
    """
    if primary.file_type in ("gpx", "fit", "srt"):
        return OVERLAY_ONLY_SMOOTH_FPS

    metadata = primary.video_metadata
    if metadata and metadata.frame_rate > 0:
        fps = metadata.frame_rate
    else:
        # Batch render sessions are created without metadata, so probe the file.
        fps = _probe_video_frame_rate(Path(primary.file_path))
    return min(fps, MAX_SMOOTH_OVERLAY_FPS) if fps is not None else None


def _probe_video_frame_rate(file_path: Path) -> float | None:
    """Read a video's average frame rate with ffprobe."""
    from gopro_overlay.ffmpeg import FFMPEG
    from gopro_overlay.ffmpeg_gopro import FFMPEGGoPro

    try:
        fps = FFMPEGGoPro(FFMPEG()).find_recording(file_path).video.frame_rate()
    except (Exception, SystemExit):
        logger.warning("Could not probe frame rate of %s", file_path, exc_info=True)
        return None
    return fps if fps > 0 else None


def _format_fps(fps: float) -> str:
    """Format a frame rate compactly without losing NTSC precision (29.97003, 60)."""
    return f"{fps:.7g}"


def generate_cli_command(
    session_id: str,
    output_file: str | None,
    layout: str,
    layout_xml_path: str | None = None,
    units_speed: str = DEFAULT_UNITS_SPEED,
    units_altitude: str = DEFAULT_UNITS_ALTITUDE,
    units_distance: str = DEFAULT_UNITS_DISTANCE,
    units_temperature: str = DEFAULT_UNITS_TEMPERATURE,
    map_style: str | None = None,
    gpx_merge_mode: str = "OVERWRITE",
    video_time_alignment: str | None = None,
    ffmpeg_profile: str | None = None,
    gps_dop_max: float = DEFAULT_GPS_DOP_MAX,
    gps_speed_max: float = DEFAULT_GPS_SPEED_MAX,
    odo_offset: float | None = None,
    smooth_animation: bool = False,
    font: str | None = None,
    font_index: int = 0,
    exclude: list[str] | None = None,
) -> tuple[str, list[str]]:
    """Generate the CLI command for full video processing.

    Supports three modes:
    1. Video only (GoPro with embedded GPS)
    2. Video + GPX/FIT merge
    3. GPX/FIT only (overlay-only mode)

    Note: All paths and values are properly shell-escaped to prevent command injection.

    Returns:
        Tuple of (command_string, temp_files) where temp_files is a list of
        temporary file paths (e.g. SRT→GPX conversions) that should be cleaned up
        after the command finishes.
    """
    import logging
    import os

    from gpstitch.services.file_manager import file_manager

    logger = logging.getLogger(__name__)

    files = file_manager.get_files(session_id)
    primary = file_manager.get_primary_file(session_id)
    secondary = file_manager.get_secondary_file(session_id)

    logger.info(f"generate_cli_command: session_id={session_id}")
    logger.info(
        f"generate_cli_command: video_time_alignment={video_time_alignment!r}, gpx_merge_mode={gpx_merge_mode!r}"
    )
    logger.info(f"generate_cli_command: files={files}")
    logger.info(f"generate_cli_command: primary={primary}")

    if not primary:
        raise ValueError(f"No primary file in session {session_id}. Available files: {files}")

    # Track temp files created during command generation (e.g. SRT→GPX)
    temp_files: list[str] = []

    primary_path = primary.file_path
    primary_type = primary.file_type

    # Auto-generate output filename if not specified
    if not output_file:
        primary_dir = os.path.dirname(primary_path)
        primary_name = os.path.splitext(os.path.basename(primary_path))[0]
        ext = get_output_extension_for_profile(ffmpeg_profile)
        output_file = os.path.join(primary_dir, f"{primary_name}_overlay{ext}")

    # Get canvas dimensions for --overlay-size. Custom templates saved from Advanced Mode
    # store the user's canvas dimensions in a sidecar JSON next to the XML; those are the
    # dimensions the widget coordinates were designed for, in every mode (video and
    # GPX/FIT/SRT-only alike). Otherwise widgets land outside a smaller overlay.
    canvas_width, canvas_height = _resolve_canvas_dims(layout, layout_xml_path)

    # For DJI SRT: always use file-modified time alignment.
    # DJI videos don't have GoPro metadata, so --use-gpx-only is required.
    # SRT telemetry comes from the same recording — time alignment is determined
    # automatically from the video's mtime vs SRT timestamps.
    # mtime_role tracks whether mtime = start or end of recording (varies by DJI model).
    srt_mtime_role = "start"
    if secondary and secondary.file_type == "srt" and primary_type == "video":
        video_time_alignment = "file-modified"

    # If secondary is SRT, convert to GPX for CLI compatibility
    secondary_gpx_path = None
    if secondary and secondary.file_type == "srt":
        from gpstitch.services.srt_parser import estimate_tz_offset

        tz_offset, srt_mtime_role = estimate_tz_offset(Path(secondary.file_path), Path(primary_path))
        secondary_gpx_path = _convert_srt_to_gpx(Path(secondary.file_path), tz_offset=tz_offset)
        temp_files.append(secondary_gpx_path)
        logger.info(f"Converted secondary SRT to GPX: {secondary_gpx_path}")

    # Resolve secondary file path (use converted GPX if SRT was converted)
    secondary_path = secondary_gpx_path or (secondary.file_path if secondary else None)

    # Map new alignment modes to CLI flag values.
    # "auto" and "manual" use file-modified — render_service sets mtime to the
    # resolved start_date (creation_time or st_ctime, optionally offset).
    # "gpx-timestamps" means no alignment (GPX used as-is).
    # "file-modified" is legacy (SRT auto-detection).
    cli_time_alignment = video_time_alignment
    if video_time_alignment in ("auto", "manual"):
        cli_time_alignment = "file-modified"
    elif video_time_alignment == "gpx-timestamps":
        cli_time_alignment = None

    # Determine mode and build command
    if secondary and primary_type == "video":
        # Mode 2: Video + GPX/FIT merge
        # Note: --video-time-start only works with --use-gpx-only in gopro-dashboard.
        # When time alignment is requested, use --use-gpx-only mode instead of --gpx-merge.
        if cli_time_alignment:
            # For SRT: choose --video-time-start or --video-time-end based on detected mtime role.
            # Different DJI models set mtime at recording start or end.
            if secondary.file_type == "srt" and srt_mtime_role == "end":
                time_arg = f"--video-time-end {shlex.quote(cli_time_alignment)}"
            else:
                time_arg = f"--video-time-start {shlex.quote(cli_time_alignment)}"
            cmd_parts = [
                "gpstitch-dashboard",
                shlex.quote(primary_path),
                shlex.quote(output_file),
                "--use-gpx-only",
                f"--gpx {shlex.quote(secondary_path)}",
                time_arg,
            ]
        else:
            cmd_parts = [
                "gpstitch-dashboard",
                shlex.quote(primary_path),
                shlex.quote(output_file),
                f"--gpx {shlex.quote(secondary_path)}",
                f"--gpx-merge {shlex.quote(gpx_merge_mode)}",
            ]
        cmd_parts.append(f"--overlay-size {canvas_width}x{canvas_height}")
    elif primary_type in ("gpx", "fit", "srt"):
        # Mode 3: GPX/FIT/SRT only (overlay-only mode)
        # Convert SRT to GPX for CLI compatibility
        gpx_primary_path = primary_path
        if primary_type == "srt":
            gpx_primary_path = _convert_srt_to_gpx(Path(primary_path))
            temp_files.append(gpx_primary_path)

        cmd_parts = [
            "gpstitch-dashboard",
            shlex.quote(output_file),
            "--use-gpx-only",
            f"--gpx {shlex.quote(gpx_primary_path)}",
            f"--overlay-size {canvas_width}x{canvas_height}",
        ]
        if cli_time_alignment:
            cmd_parts.append(f"--video-time-start {shlex.quote(cli_time_alignment)}")
    elif primary_type == "video" and getattr(primary.video_metadata, "has_dji_meta", False) is True and not secondary:
        # Mode 4: DJI Action video with embedded GPS (DJI meta stream)
        # Extract GPS → convert to GPX temp file → use --use-gpx-only
        dji_meta_gpx_path = _convert_dji_meta_to_gpx(Path(primary_path))
        temp_files.append(dji_meta_gpx_path)
        logger.info(f"Converted DJI meta GPS to GPX: {dji_meta_gpx_path}")

        cmd_parts = [
            "gpstitch-dashboard",
            shlex.quote(primary_path),
            shlex.quote(output_file),
            "--use-gpx-only",
            f"--gpx {shlex.quote(dji_meta_gpx_path)}",
            f"--video-time-start {shlex.quote('file-modified')}",
        ]
        cmd_parts.append(f"--overlay-size {canvas_width}x{canvas_height}")
    elif (
        primary_type == "video" and getattr(primary.video_metadata, "has_novatek_gps", False) is True and not secondary
    ):
        # Mode 5: dashcam video with embedded Novatek freeGPS blocks (Viofo et al).
        # Like DJI meta: extract GPS -> GPX temp file -> --use-gpx-only, since the
        # video has no GoPro metadata stream for gopro-dashboard to read.
        novatek_gpx_path = _convert_novatek_to_gpx(Path(primary_path))
        temp_files.append(novatek_gpx_path)
        logger.info(f"Converted Novatek GPS to GPX: {novatek_gpx_path}")

        cmd_parts = [
            "gpstitch-dashboard",
            shlex.quote(primary_path),
            shlex.quote(output_file),
            "--use-gpx-only",
            f"--gpx {shlex.quote(novatek_gpx_path)}",
            f"--video-time-start {shlex.quote('file-modified')}",
        ]
        cmd_parts.append(f"--overlay-size {canvas_width}x{canvas_height}")
    else:
        # Mode 1: Video only (default - GoPro with embedded GPS)
        # Note: --video-time-start is not valid without --use-gpx-only
        cmd_parts = [
            "gpstitch-dashboard",
            shlex.quote(primary_path),
            shlex.quote(output_file),
        ]
        cmd_parts.append(f"--overlay-size {canvas_width}x{canvas_height}")

    # Handle layout - either custom XML or predefined
    if layout_xml_path:
        # Custom template: use --layout xml --layout-xml <path>
        cmd_parts.append("--layout xml")
        cmd_parts.append(f"--layout-xml {shlex.quote(layout_xml_path)}")
    else:
        # Check if layout is a gpstitch custom layout (e.g. dji-drone-1920x1080)
        local_layout = _resolve_layout_path(layout)
        if local_layout.exists():
            cmd_parts.append("--layout xml")
            cmd_parts.append(f"--layout-xml {shlex.quote(str(local_layout))}")
        else:
            # gopro-dashboard.py only accepts: default, speed-awareness, xml
            if layout.startswith("default-"):
                cmd_parts.append("--layout default")
            elif layout == "speed-awareness":
                cmd_parts.append("--layout speed-awareness")
            else:
                # All other layouts are XML files in gopro_overlay/layouts/
                xml_path = _resolve_gopro_overlay_layout_path(layout)
                cmd_parts.append("--layout xml")
                cmd_parts.append(f"--layout-xml {shlex.quote(str(xml_path))}")

    # Exclude specific named components from the overlay layout.
    # gopro-dashboard declares --exclude with nargs="+" and action="store", so all
    # names must follow a single --exclude flag (placed after positional args).
    excluded = normalize_exclude_list(exclude)
    if excluded:
        cmd_parts.append("--exclude " + " ".join(shlex.quote(name) for name in excluded))

    # Always add unit options (CLI defaults differ from UI defaults)
    cmd_parts.append(f"--units-speed {shlex.quote(units_speed)}")
    cmd_parts.append(f"--units-altitude {shlex.quote(units_altitude)}")
    cmd_parts.append(f"--units-distance {shlex.quote(units_distance)}")
    cmd_parts.append(f"--units-temperature {shlex.quote(units_temperature)}")

    # Always load extra GoPro telemetry tracks (ACCL/GRAV/CORI).
    # gopro-dashboard.py defaults --load to an empty set, which skips these
    # tracks for performance. GPStitch needs them so that metric widgets bound
    # to accl.*, grav.*, and ori.pitch/roll/yaw render correctly in the final
    # video — matching the editor preview, which loads all tracks by default.
    # The flag is a no-op in --use-gpx-only paths (GPX/FIT/SRT/DJI meta), since
    # gopro-dashboard only consumes it when loading GPMF from a GoPro video.
    # See GitHub issue #15.
    cmd_parts.append("--load ACCL GRAV CORI")

    # Always add map style if specified
    if map_style:
        cmd_parts.append(f"--map-style {shlex.quote(map_style)}")

    # Add font option: the user's choice, else auto-detect (Roboto-Medium.ttf is the CLI default)
    font_path, face_index = _find_available_font(font, font_index)
    if font_path and font_path != "Roboto-Medium.ttf":
        cmd_parts.append(f"--font {shlex.quote(font_path)}")
    if face_index:
        cmd_parts.append(f"{TS_FONT_INDEX_ARG} {face_index}")

    # Add FFmpeg profile if specified
    if ffmpeg_profile:
        cmd_parts.append(f"--profile {shlex.quote(ffmpeg_profile)}")

    # Point the render subprocess at the same gopro-overlay config dir the UI
    # reads profiles from. Only emitted when it differs from gopro-overlay's
    # default (~/.gopro-graphics) — otherwise the subprocess already uses it.
    if settings.gopro_config_dir != Path.home() / ".gopro-graphics":
        cmd_parts.append(f"--config-dir {shlex.quote(str(settings.gopro_config_dir))}")

    # Add GPS filter parameters
    if gps_dop_max is not None:
        cmd_parts.append(f"--gps-dop-max {gps_dop_max}")
    if gps_speed_max is not None:
        cmd_parts.append(f"--gps-speed-max {gps_speed_max}")

    # Pass original SRT path to wrapper for camera metrics preservation.
    if secondary and secondary.file_type == "srt":
        cmd_parts.append(f"{TS_SRT_SOURCE_ARG} {shlex.quote(secondary.file_path)}")
        cmd_parts.append(f"{TS_SRT_VIDEO_ARG} {shlex.quote(primary_path)}")
    elif primary_type == "srt":
        # No --ts-srt-video: SRT-only mode has no video for tz-offset estimation
        cmd_parts.append(f"{TS_SRT_SOURCE_ARG} {shlex.quote(primary_path)}")

    # Pass DJI meta source path to wrapper for protobuf GPS loading.
    if getattr(primary.video_metadata, "has_dji_meta", False) is True and not secondary:
        cmd_parts.append(f"{TS_DJI_META_SOURCE_ARG} {shlex.quote(primary_path)}")

    # Pass Novatek source path to wrapper for direct freeGPS loading.
    if getattr(primary.video_metadata, "has_novatek_gps", False) is True and not secondary:
        cmd_parts.append(f"{TS_NOVATEK_SOURCE_ARG} {shlex.quote(primary_path)}")

    # Pass odo offset for shared GPX batch render.
    # The wrapper strips this arg and patches calculate_odo() to start from offset.
    if odo_offset is not None:
        cmd_parts.append(f"{TS_ODO_OFFSET_ARG} {odo_offset:.3f}")

    # Draw the overlay at the video frame rate instead of gopro-dashboard's fixed 10 FPS.
    # The wrapper strips this arg and patches frame stepping, ffmpeg input rate and
    # draw-time interpolation to match.
    if smooth_animation:
        overlay_fps = _resolve_smooth_overlay_fps(primary)
        if overlay_fps is None:
            logger.warning(
                "Smooth animation requested but frame rate of %s is unknown; using %g FPS",
                primary_path,
                DEFAULT_OVERLAY_FPS,
            )
        elif overlay_fps > DEFAULT_OVERLAY_FPS:  # slower videos gain nothing over the stock rate
            cmd_parts.append(f"{TS_OVERLAY_FPS_ARG} {_format_fps(overlay_fps)}")

    return " ".join(cmd_parts), temp_files
