"""Pydantic request/response models for GPStitch API."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from gpstitch.constants import (
    DEFAULT_GPS_DOP_MAX,
    DEFAULT_GPS_SPEED_MAX,
    DEFAULT_UNITS_ALTITUDE,
    DEFAULT_UNITS_DISTANCE,
    DEFAULT_UNITS_SPEED,
    DEFAULT_UNITS_TEMPERATURE,
)


class FileRole(StrEnum):
    """Role of a file in the session."""

    PRIMARY = "primary"  # Main video or GPX/FIT for overlay-only mode
    SECONDARY = "secondary"  # GPX/FIT to merge with video


class VideoMetadata(BaseModel):
    """Metadata extracted from a video file."""

    width: int
    height: int
    duration_seconds: float
    frame_count: int
    frame_rate: float
    has_gps: bool
    has_dji_meta: bool = False
    dji_meta_point_count: int | None = None
    has_novatek_gps: bool = False
    novatek_gps_point_count: int | None = None


class GpxFitMetadata(BaseModel):
    """Metadata extracted from a GPX or FIT file."""

    gps_point_count: int
    duration_seconds: float | None = None


# Type alias for GPS quality scores
GPSQualityScore = Literal["excellent", "good", "ok", "poor", "no_signal"]


class GPSQualityReport(BaseModel):
    """GPS signal quality analysis report."""

    # General statistics
    total_points: int = Field(description="Total number of GPS data points")
    locked_points: int = Field(description="Number of points with GPS lock")
    lock_rate: float = Field(description="Percentage of points with GPS lock (0-100)")

    # DOP (Dilution of Precision) statistics
    dop_min: float | None = Field(default=None, description="Minimum DOP value")
    dop_max: float | None = Field(default=None, description="Maximum DOP value")
    dop_mean: float | None = Field(default=None, description="Mean DOP value")
    dop_median: float | None = Field(default=None, description="Median DOP value")

    # Quality distribution (point counts by DOP range)
    excellent_count: int = Field(default=0, description="Points with DOP < 2")
    good_count: int = Field(default=0, description="Points with DOP 2-5")
    moderate_count: int = Field(default=0, description="Points with DOP 5-10")
    poor_count: int = Field(default=0, description="Points with DOP > 10")

    # Overall assessment
    quality_score: GPSQualityScore = Field(description="Overall quality rating")
    usable_percentage: float = Field(description="Percentage of points with acceptable quality (DOP < 10)")

    # User guidance
    warnings: list[str] = Field(default_factory=list, description="Warning messages for the user")


class FileInfo(BaseModel):
    """Information about a file in the session."""

    filename: str
    file_path: str
    file_type: str  # "video", "gpx", "fit", "srt"
    role: FileRole
    video_metadata: VideoMetadata | None = None
    gpx_fit_metadata: GpxFitMetadata | None = None
    gps_quality: GPSQualityReport | None = None


class GpxFitOptions(BaseModel):
    """Options for GPX/FIT processing."""

    merge_mode: str = "OVERWRITE"  # "EXTEND" or "OVERWRITE"
    video_time_alignment: Literal["auto", "gpx-timestamps", "manual"] = "auto"
    time_offset_seconds: int = 0


class UploadResponse(BaseModel):
    """Response from file upload endpoint."""

    session_id: str
    files: list[FileInfo]  # All files in session with roles


class LayoutComponentInfo(BaseModel):
    """A named widget/component inside a layout XML that can be excluded."""

    name: str
    label: str
    parent: str | None = None


class LayoutInfo(BaseModel):
    """Information about an available layout."""

    name: str
    display_name: str
    width: int
    height: int
    requires_cairo: bool = False
    components: list[LayoutComponentInfo] = Field(default_factory=list)


class LayoutsResponse(BaseModel):
    """Response from layouts endpoint."""

    layouts: list[LayoutInfo]
    cairo_available: bool = False


class UnitOption(BaseModel):
    """A single unit option."""

    value: str
    label: str


class UnitCategory(BaseModel):
    """A category of units with available options."""

    name: str
    label: str
    options: list[UnitOption]
    default: str


class UnitOptionsResponse(BaseModel):
    """Response from unit options endpoint."""

    categories: list[UnitCategory]


class MapStyleOption(BaseModel):
    """A single map style option."""

    name: str
    display_name: str
    requires_api_key: bool = False


class MapStylesResponse(BaseModel):
    """Response from map styles endpoint."""

    styles: list[MapStyleOption]


class FontOption(BaseModel):
    """A single installed font face."""

    id: str
    path: str
    index: int  # Face index within the file; non-zero only for .ttc collections
    family: str
    style: str


class FontsResponse(BaseModel):
    """Response from fonts endpoint."""

    fonts: list[FontOption]


class FFmpegProfileOption(BaseModel):
    """A single FFmpeg profile option."""

    name: str
    display_name: str
    description: str
    is_builtin: bool = True


class FFmpegProfilesResponse(BaseModel):
    """Response from FFmpeg profiles endpoint."""

    profiles: list[FFmpegProfileOption]


class FontSelection(BaseModel):
    """Overlay font fields shared by preview, command and render requests."""

    font: str | None = None  # Font file path; None = auto-detect
    font_index: int = Field(default=0, ge=0)  # Face index within a .ttc font collection


def normalize_exclude_list(values: list[str] | None) -> list[str]:
    """Validate and normalize excluded layout widget names.

    Strips surrounding whitespace, skips empty strings, deduplicates preserving
    order, and rejects names that start with ``-`` or contain whitespace (which
    would break ``argparse`` parsing of ``--exclude`` in ``gopro-dashboard.py``).
    """
    if values is None:
        return []

    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError("Excluded widget names must be strings")
        name = raw.strip()
        if not name:
            continue
        if name.startswith("-"):
            raise ValueError(f"Invalid excluded widget name {name!r}: cannot start with '-'")
        if any(ch.isspace() for ch in name):
            raise ValueError(f"Invalid excluded widget name {name!r}: cannot contain whitespace")
        if name not in seen:
            seen.add(name)
            normalized.append(name)
    return normalized


class WidgetExclusion(BaseModel):
    """Excluded layout widget names shared by preview, command and render requests."""

    exclude: list[str] = Field(default_factory=list)

    @field_validator("exclude", mode="before")
    @classmethod
    def _validate_exclude(cls, value: object) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, (list, tuple)):
            raise ValueError("exclude must be a list of widget names")
        return normalize_exclude_list(list(value))


class PreviewRequest(FontSelection, WidgetExclusion):
    """Request for generating a preview image."""

    session_id: str
    layout: str = "default-1920x1080"
    frame_time_ms: int = Field(default=0, ge=0)
    units_speed: str = DEFAULT_UNITS_SPEED
    units_altitude: str = DEFAULT_UNITS_ALTITUDE
    units_distance: str = DEFAULT_UNITS_DISTANCE
    units_temperature: str = DEFAULT_UNITS_TEMPERATURE
    map_style: str | None = None
    gps_dop_max: float = DEFAULT_GPS_DOP_MAX
    gps_speed_max: float = DEFAULT_GPS_SPEED_MAX
    video_time_alignment: Literal["auto", "gpx-timestamps", "manual"] = "auto"
    time_offset_seconds: int = 0


class PreviewResponse(BaseModel):
    """Response from preview generation endpoint."""

    image_base64: str
    width: int
    height: int
    frame_time_ms: int


class CommandRequest(FontSelection, WidgetExclusion):
    """Request for generating a CLI command."""

    session_id: str
    layout: str = "default-1920x1080"
    layout_xml_path: str | None = None  # Path to custom template XML
    output_filename: str | None = None  # Auto-generated from input if not specified
    units_speed: str = DEFAULT_UNITS_SPEED
    units_altitude: str = DEFAULT_UNITS_ALTITUDE
    units_distance: str = DEFAULT_UNITS_DISTANCE
    units_temperature: str = DEFAULT_UNITS_TEMPERATURE
    map_style: str | None = None
    gpx_fit_options: GpxFitOptions | None = None  # GPX/FIT merge options
    ffmpeg_profile: str | None = None  # FFmpeg encoding profile
    smooth_animation: bool = False  # Draw overlay at video frame rate instead of 10 FPS


class CommandResponse(BaseModel):
    """Response from command generation endpoint."""

    command: str
    input_file: str


class ErrorResponse(BaseModel):
    """Standard error response."""

    error: str
    detail: str | None = None


class LocalFileRequest(BaseModel):
    """Request for using a local file path."""

    file_path: str
    session_id: str | None = None


class SecondaryFileRequest(BaseModel):
    """Request for adding a secondary GPX/FIT file."""

    session_id: str
    file_path: str  # For local mode


class ConfigResponse(BaseModel):
    """Response with app configuration."""

    local_mode: bool
    max_upload_size_bytes: int
    allowed_extensions: list[str]


# Template management models
class TemplateInfo(BaseModel):
    """Information about a saved template."""

    name: str
    file_path: str
    created_at: str | None = None
    modified_at: str | None = None
    canvas_width: int = 1920
    canvas_height: int = 1080
    description: str | None = None


class SaveTemplateRequest(BaseModel):
    """Request to save a custom template."""

    name: str
    layout: dict  # EditorLayout as dict from frontend
    description: str | None = None


class SaveTemplateResponse(BaseModel):
    """Response from saving template."""

    name: str
    file_path: str
    success: bool = True


class TemplateListResponse(BaseModel):
    """Response with list of templates."""

    templates: list[TemplateInfo]


class RenameTemplateRequest(BaseModel):
    """Request to rename a template."""

    new_name: str
