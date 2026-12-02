"""Time sync analysis API endpoint."""

import asyncio
import datetime
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import APIRouter, HTTPException
from gopro_overlay.timeseries import Timeseries
from pydantic import BaseModel, Field

from gpstitch.models.schemas import FileRole
from gpstitch.services.file_manager import file_manager
from gpstitch.services.renderer import (
    _align_timezone,
    _extract_creation_time,
    _get_gps_time_range,
    _validate_creation_time,
)

logger = logging.getLogger(__name__)

router = APIRouter()
_executor = ThreadPoolExecutor(max_workers=2)


class TimeSyncAnalyzeRequest(BaseModel):
    session_id: str
    time_offset_seconds: int = 0


class OverlapInfo(BaseModel):
    points: int
    distance_m: float
    avg_speed_kph: float


class TimeSyncAnalyzeResponse(BaseModel):
    video_start: str = Field(description="ISO UTC datetime string")
    video_duration_sec: float
    source: str = Field(
        description="'media-created' | 'system-tz' | 'exhaustive' | 'mtime' | 'file-created' | 'failed'"
    )
    overlap: OverlapInfo | None = None
    gps_start: str | None = Field(default=None, description="GPS track start time, ISO UTC")
    gps_end: str | None = Field(default=None, description="GPS track end time, ISO UTC")
    tz_correction_hours: float | None = Field(
        default=None, description="Timezone correction applied (hours), e.g. +7.0 or -5.75"
    )
    correction_reason: str | None = Field(default=None, description="Human-readable reason for the applied correction")
    suggested_manual_offset_seconds: int | None = Field(
        default=None, description="Suggested offset for Manual mode when auto-alignment failed"
    )


def _get_video_duration(file_path: Path) -> float:
    """Get video duration in seconds via ffprobe."""
    from gopro_overlay.ffmpeg import FFMPEG
    from gopro_overlay.ffmpeg_gopro import FFMPEGGoPro

    ffmpeg = FFMPEG()
    ffmpeg_gopro = FFMPEGGoPro(ffmpeg)
    recording = ffmpeg_gopro.find_recording(file_path)
    return recording.video.duration.millis() / 1000.0


def _haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance between two GPS points in meters using Haversine formula."""
    R = 6371000  # Earth radius in meters
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    return R * c


def _calculate_overlap(
    video_start: datetime.datetime,
    video_duration_sec: float,
    gpx_path: Path,
) -> OverlapInfo | None:
    """Calculate overlap between video time range and a GPX/FIT track."""
    from gopro_overlay.loading import load_external
    from gopro_overlay.units import units

    try:
        timeseries = load_external(gpx_path, units)
        return _summarize_overlap(timeseries, _align_timezone(video_start, timeseries), video_duration_sec)
    except (Exception, SystemExit) as e:
        logger.warning("Failed to calculate overlap: %s", e)
        return None


def _summarize_overlap(
    timeseries: Timeseries,
    video_start: datetime.datetime,
    video_duration_sec: float,
) -> OverlapInfo | None:
    """Summarize aligned telemetry points inside the video interval."""
    video_end = video_start + datetime.timedelta(seconds=video_duration_sec)
    entries = [e for e in timeseries.items() if e.dt is not None and video_start <= e.dt <= video_end]
    if not entries:
        return None

    total_distance_m = 0.0
    for prev, curr in zip(entries, entries[1:], strict=False):
        if prev.point is not None and curr.point is not None:
            total_distance_m += _haversine_distance(prev.point.lat, prev.point.lon, curr.point.lat, curr.point.lon)

    time_span = (entries[-1].dt - entries[0].dt).total_seconds()
    avg_speed_kph = total_distance_m * 3.6 / time_span if time_span > 0 else 0.0
    return OverlapInfo(
        points=len(entries),
        distance_m=round(total_distance_m, 1),
        avg_speed_kph=round(avg_speed_kph, 1),
    )


def _analyze_srt_track(
    path: Path,
    video_path: Path,
    video_duration_sec: float,
) -> tuple[datetime.datetime, OverlapInfo | None, datetime.datetime, datetime.datetime] | None:
    """Return the automatic SRT alignment, overlap and full track bounds in UTC."""
    from gopro_overlay.units import units

    from gpstitch.services.srt_parser import (
        calc_sample_rate,
        estimate_srt_fps,
        parse_srt,
        resolve_srt_video_alignment,
        srt_to_timeseries,
    )

    try:
        points = parse_srt(path)
        alignment = resolve_srt_video_alignment(video_path, points, video_duration_sec)
        if alignment is None:
            return None

        start, local_offset = alignment
        first = (min(p.dt for p in points) - local_offset).replace(tzinfo=datetime.UTC)
        last = (max(p.dt for p in points) - local_offset).replace(tzinfo=datetime.UTC)
        sample_rate = calc_sample_rate(estimate_srt_fps(path, points=points), 1)
        timeseries = srt_to_timeseries(points, units, sample_rate)
        overlap = _summarize_overlap(timeseries, start.replace(tzinfo=None) + local_offset, video_duration_sec)
        return start, overlap, first, last
    except (Exception, SystemExit) as e:
        logger.warning("Failed to analyze SRT time range: %s", e)
        return None


@router.post("/time-sync/analyze", response_model=TimeSyncAnalyzeResponse)
async def analyze_time_sync(request: TimeSyncAnalyzeRequest) -> TimeSyncAnalyzeResponse:
    """Analyze time alignment between video and GPX data.

    Returns video start time (from metadata or file stat), duration,
    and overlap information with GPX track if available.
    """
    # Get primary video file
    primary = file_manager.get_file_by_role(request.session_id, FileRole.PRIMARY)
    if not primary:
        raise HTTPException(status_code=404, detail="No primary video file in session")

    if primary.file_type != "video":
        raise HTTPException(
            status_code=400,
            detail="Primary file must be a video for time sync analysis",
        )

    video_path = Path(primary.file_path)
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="Video file not found")

    # Get optional secondary GPX file path
    gpx_path = None
    secondary = file_manager.get_file_by_role(request.session_id, FileRole.SECONDARY)
    if secondary:
        p = Path(secondary.file_path)
        if p.exists():
            gpx_path = p

    # Run blocking I/O (ffprobe, GPX parsing) in thread pool
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            _executor,
            _analyze_sync,
            video_path,
            request.time_offset_seconds,
            gpx_path,
        )
    except Exception as e:
        logger.exception("Time sync analysis failed")
        raise HTTPException(status_code=500, detail="Analysis failed") from e

    return result


def _analyze_sync(
    video_path: Path,
    time_offset_seconds: int,
    gpx_path: Path | None,
) -> TimeSyncAnalyzeResponse:
    """Run blocking time sync analysis (ffprobe + GPX parsing)."""
    # Get video duration (needed for creation_time validation)
    try:
        video_duration_sec = _get_video_duration(video_path)
    except Exception as e:
        logger.warning("Failed to get video duration for creation_time validation: %s", e)
        video_duration_sec = 0.0

    # Extract creation time
    creation_time = _extract_creation_time(video_path)
    tz_correction_hours = None
    correction_reason = None
    suggested_manual_offset_seconds = None
    if creation_time is not None:
        # Cross-validate against GPS data to detect cameras with local-time creation_time
        result = _validate_creation_time(video_path, creation_time, video_duration_sec, gpx_path)
        video_start = result.time

        if result.correction_type == "system-tz":
            source = "system-tz"
            tz_correction_hours = result.tz_correction_hours
            hours = result.tz_correction_hours
            correction_reason = f"Auto-detected from your system timezone (UTC{hours:+.1f})"
        elif result.correction_type == "exhaustive":
            source = "exhaustive"
            tz_correction_hours = result.tz_correction_hours
            hours = result.tz_correction_hours
            correction_reason = f"Auto-detected from GPS overlap search ({hours:+.1f}h)"
        elif result.correction_type == "mtime":
            source = "mtime"
            correction_reason = "Using file modification time (creation_time didn't match)"
        elif result.suggested_offset_seconds is not None:
            source = "failed"
            suggested_manual_offset_seconds = result.suggested_offset_seconds
        else:
            source = "media-created"
    else:
        from gopro_overlay.ffmpeg_gopro import filestat

        fstat = filestat(video_path)
        video_start = fstat.ctime
        source = "file-created"

    overlap = None
    gps_start_iso = None
    gps_end_iso = None
    if gpx_path is not None and gpx_path.suffix.lower() == ".srt":
        # DJI SRT sidecars use automatic recording alignment, as in final render.
        srt_analysis = _analyze_srt_track(gpx_path, video_path, video_duration_sec)
        if srt_analysis is not None:
            video_start, overlap, first, last = srt_analysis
            source = "mtime"
            correction_reason = "Using DJI recording modification time"
            gps_start_iso, gps_end_iso = first.isoformat(), last.isoformat()
    else:
        if time_offset_seconds:
            video_start += datetime.timedelta(seconds=time_offset_seconds)
        if gpx_path is not None:
            overlap = _calculate_overlap(video_start, video_duration_sec, gpx_path)
            gps_range = _get_gps_time_range(gpx_path)
            if gps_range:
                gps_start_iso = datetime.datetime.fromtimestamp(gps_range[0], tz=datetime.UTC).isoformat()
                gps_end_iso = datetime.datetime.fromtimestamp(gps_range[1], tz=datetime.UTC).isoformat()

    return TimeSyncAnalyzeResponse(
        video_start=video_start.isoformat(),
        video_duration_sec=round(video_duration_sec, 1),
        source=source,
        overlap=overlap,
        gps_start=gps_start_iso,
        gps_end=gps_end_iso,
        tz_correction_hours=tz_correction_hours,
        correction_reason=correction_reason,
        suggested_manual_offset_seconds=suggested_manual_offset_seconds,
    )
