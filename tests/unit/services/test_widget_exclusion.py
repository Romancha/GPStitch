"""Unit tests for layout widget exclusion (Issue #16)."""

import shlex
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from gopro_overlay.arguments import gopro_dashboard_arguments
from pydantic import ValidationError

from gpstitch.models.job import Job, RenderJobConfig
from gpstitch.models.schemas import CommandRequest, PreviewRequest, WidgetExclusion, normalize_exclude_list
from gpstitch.services.renderer import (
    _extract_layout_components,
    _format_component_label,
    generate_cli_command,
    get_available_layouts,
    render_preview,
)

TEST_GPX = Path(__file__).parent.parent.parent / "fixtures" / "videos" / "hiking_activity.gpx"


@pytest.fixture
def video_session(monkeypatch):
    from gpstitch.models.schemas import FileInfo, FileRole
    from gpstitch.services import file_manager as fm_module

    manager = MagicMock()
    primary = FileInfo(filename="video.mp4", file_path="/tmp/video.mp4", file_type="video", role=FileRole.PRIMARY)
    manager.get_files.return_value = [primary]
    manager.get_primary_file.return_value = primary
    manager.get_secondary_file.return_value = None
    monkeypatch.setattr(fm_module, "file_manager", manager)
    return manager


@pytest.fixture
def merge_session(monkeypatch):
    from gpstitch.models.schemas import FileInfo, FileRole
    from gpstitch.services import file_manager as fm_module

    manager = MagicMock()
    primary = FileInfo(filename="video.mp4", file_path="/tmp/video.mp4", file_type="video", role=FileRole.PRIMARY)
    secondary = FileInfo(filename="track.gpx", file_path="/tmp/track.gpx", file_type="gpx", role=FileRole.SECONDARY)
    manager.get_files.return_value = [primary, secondary]
    manager.get_primary_file.return_value = primary
    manager.get_secondary_file.return_value = secondary
    monkeypatch.setattr(fm_module, "file_manager", manager)
    return manager


@pytest.fixture
def gpx_only_session(monkeypatch):
    from gpstitch.models.schemas import FileInfo, FileRole
    from gpstitch.services import file_manager as fm_module

    manager = MagicMock()
    primary = FileInfo(filename="track.gpx", file_path="/tmp/track.gpx", file_type="gpx", role=FileRole.PRIMARY)
    manager.get_files.return_value = [primary]
    manager.get_primary_file.return_value = primary
    manager.get_secondary_file.return_value = None
    monkeypatch.setattr(fm_module, "file_manager", manager)
    return manager


class TestFormatComponentLabel:
    """Tests for human-readable component label formatting."""

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("big_mph", "Speed"),
            ("big_kph", "Speed"),
            ("gps_info", "GPS Info"),
            ("gps-lock", "GPS Lock"),
            ("date_and_time", "Date & Time"),
            ("date_time", "Date & Time"),
            ("camera_info", "Camera Info"),
            ("camera_info_2", "Camera Info 2"),
            ("moving_map", "Moving Map"),
            ("journey_map", "Journey Map"),
            ("heartbeat-zone", "Heartbeat Zone"),
            ("power-zone", "Power Zone"),
            ("dji_telemetry", "DJI Telemetry"),
            ("gps_signal", "GPS Signal"),
        ],
    )
    def test_label_formatting(self, name: str, expected: str):
        assert _format_component_label(name) == expected


class TestExtractLayoutComponents:
    """Tests for XML component extraction across all 17 built-in layouts and edge cases."""

    def test_all_17_builtin_layouts_extracted(self):
        layouts = {layout.name: layout for layout in get_available_layouts()}
        expected_names = {
            "dji-drone-1920x1080",
            "dji-drone-2720x1530",
            "dji-drone-3840x2160",
            "dji-drone-5120x2700",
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
        }
        assert expected_names.issubset(layouts.keys())

        # default-1920x1080 and default-3840x2160: 12 components with nested gps-lock
        for name in ("default-1920x1080", "default-3840x2160"):
            comps = [(c.name, c.label, c.parent) for c in layouts[name].components]
            assert len(comps) == 12
            assert ("gps_info", "GPS Info", None) in comps
            assert ("gps-lock", "GPS Lock", "gps_info") in comps
            assert ("big_mph", "Speed", None) in comps
            assert ("moving_map", "Moving Map", None) in comps
            assert ("journey_map", "Journey Map", None) in comps

        # default-2688x1512 and default-2704x1520: unnamed <translate> wrappers are transparent
        for name in ("default-2688x1512", "default-2704x1520"):
            comps = [(c.name, c.label, c.parent) for c in layouts[name].components]
            assert len(comps) == 14
            assert ("date_and_time", "Date & Time", None) in comps
            assert ("date_date", "Date Date", "date_and_time") in comps
            assert ("date_time", "Date & Time", "date_and_time") in comps
            assert ("gps-lock", "GPS Lock", "gps_info") in comps
            assert ("big_mph", "Speed", None) in comps
            assert ("moving_map", "Moving Map", None) in comps

        # power-1920x1080: nested heartbeat-zone and power-zone
        power_comps = [(c.name, c.label, c.parent) for c in layouts["power-1920x1080"].components]
        assert len(power_comps) == 14
        assert ("big_kph", "Speed", None) in power_comps
        assert ("heartbeat-zone", "Heartbeat Zone", "heartbeat") in power_comps
        assert ("power-zone", "Power Zone", "power") in power_comps
        assert ("gps-lock", "GPS Lock", "gps_info") in power_comps

        # dji-drone-*: 11 components including camera_info, camera_info_2, nested gps-lock
        for name in (
            "dji-drone-1920x1080",
            "dji-drone-2720x1530",
            "dji-drone-3840x2160",
            "dji-drone-5120x2700",
        ):
            comps = [(c.name, c.label, c.parent) for c in layouts[name].components]
            assert len(comps) == 11
            assert ("date_time", "Date & Time", None) in comps
            assert ("camera_info", "Camera Info", None) in comps
            assert ("camera_info_2", "Camera Info 2", None) in comps
            assert ("gps-lock", "GPS Lock", "gps_info") in comps

        # moto_*: unnamed <translate> wrappers expose metrics, moving_map, chart at root
        for name in (
            "moto_1080",
            "moto_1080_2bars",
            "moto_1080_needle",
            "moto_2160",
            "moto_2160_2bars",
            "moto_2160_needle",
        ):
            comps = [(c.name, c.parent) for c in layouts[name].components]
            assert comps == [("metrics", None), ("moving_map", None), ("chart", None)]

        # example and example-2
        assert len(layouts["example"].components) == 10
        assert layouts["example-2"].components == []

    def test_edge_cases_unnamed_containers_duplicates_and_invalid_names(self):
        xml = """
        <layout>
            <translate x="10" y="10">
                <composite name=" outer ">
                    <frame>
                        <component name="inner"/>
                        <component name="inner"/>
                        <component name="-bad-flag"/>
                        <component name="bad name"/>
                        <component name="   "/>
                    </frame>
                </composite>
            </translate>
        </layout>
        """
        comps = _extract_layout_components(xml)
        assert [(c.name, c.parent) for c in comps] == [
            ("outer", None),
            ("inner", "outer"),
        ]

    def test_malformed_xml_returns_empty_list(self):
        assert _extract_layout_components("<layout><unclosed>") == []


class TestWidgetExclusionValidation:
    """Tests for WidgetExclusion mixin and normalize_exclude_list."""

    def test_defaults_and_normalization(self):
        assert WidgetExclusion().exclude == []
        assert WidgetExclusion(exclude=None).exclude == []  # type: ignore[arg-type]
        assert WidgetExclusion(exclude=["  moving_map  ", "", "   ", "gps-lock", "moving_map"]).exclude == [
            "moving_map",
            "gps-lock",
        ]

    @pytest.mark.parametrize(
        "bad_value",
        [
            ["-foo"],
            ["--layout"],
            ["moving map"],
            ["gps\tlock"],
            ["gps\nlock"],
            "moving_map",
            [123],
        ],
    )
    def test_rejects_invalid_values(self, bad_value):
        with pytest.raises(ValidationError):
            WidgetExclusion(exclude=bad_value)  # type: ignore[arg-type]

    def test_request_models_inherit_validation(self):
        req = PreviewRequest(session_id="s1", exclude=[" moving_map ", "moving_map"])
        assert req.exclude == ["moving_map"]

        cmd_req = CommandRequest(session_id="s1", exclude=["gps_info", "journey_map"])
        assert cmd_req.exclude == ["gps_info", "journey_map"]

        with pytest.raises(ValidationError):
            PreviewRequest(session_id="s1", exclude=["--evil"])

    def test_old_job_json_without_exclude_loads(self):
        config = RenderJobConfig.model_validate_json('{"session_id": "s", "layout": "default", "output_file": "o.mp4"}')
        assert config.exclude == []

        config_null = RenderJobConfig.model_validate_json(
            '{"session_id": "s", "layout": "default", "output_file": "o.mp4", "exclude": null}'
        )
        assert config_null.exclude == []

        job = Job.model_validate_json(
            '{"id": "j1", "config": {"session_id": "s", "layout": "default", "output_file": "o.mp4"}, '
            '"created_at": "2026-01-01T00:00:00Z"}'
        )
        assert job.config.exclude == []


class TestGenerateCliCommandExclude:
    """Tests for --exclude flag generation and real argparse compatibility."""

    def test_no_exclude_flag_when_empty(self, video_session):
        cmd, _ = generate_cli_command(
            session_id="test", output_file="/tmp/out.mp4", layout="default-1920x1080", exclude=[]
        )
        assert "--exclude" not in cmd

    def test_single_and_multiple_exclude_single_flag_and_argparse(self, video_session):
        cmd, _ = generate_cli_command(
            session_id="test",
            output_file="/tmp/out.mp4",
            layout="default-1920x1080",
            exclude=[" moving_map ", "journey_map", "moving_map", "gps-lock"],
        )
        tokens = shlex.split(cmd)
        assert tokens.count("--exclude") == 1
        assert "--exclude moving_map journey_map gps-lock" in cmd

        # Verify gopro-dashboard.py's actual argparse parser parses input, output, and all excluded names
        parsed = gopro_dashboard_arguments(tokens[1:])
        assert parsed.input == Path("/tmp/video.mp4")
        assert parsed.output == Path("/tmp/out.mp4")
        assert parsed.exclude == ["moving_map", "journey_map", "gps-lock"]

    def test_argparse_compatibility_gpx_only_mode(self, gpx_only_session):
        cmd_gpx, _ = generate_cli_command(
            session_id="test",
            output_file="/tmp/overlay.mov",
            layout="default-1920x1080",
            exclude=["big_mph", "moving_map"],
        )
        parsed_gpx = gopro_dashboard_arguments(shlex.split(cmd_gpx)[1:])
        assert parsed_gpx.input is None
        assert parsed_gpx.exclude == ["big_mph", "moving_map"]
        assert parsed_gpx.output == Path("/tmp/overlay.mov")

    def test_argparse_compatibility_video_merge_mode(self, merge_session):
        cmd, _ = generate_cli_command(
            session_id="test",
            output_file="/tmp/merged.mp4",
            layout="default-1920x1080",
            video_time_alignment="auto",
            exclude=["date_and_time", "gps_info"],
        )
        parsed = gopro_dashboard_arguments(shlex.split(cmd)[1:])
        assert parsed.input == Path("/tmp/video.mp4")
        assert parsed.output == Path("/tmp/merged.mp4")
        assert parsed.exclude == ["date_and_time", "gps_info"]

    def test_generate_cli_command_rejects_invalid_exclude(self, video_session):
        with pytest.raises(ValueError, match="cannot start with '-'"):
            generate_cli_command(
                session_id="test",
                output_file="/tmp/out.mp4",
                layout="default-1920x1080",
                exclude=["--bad"],
            )
        assert normalize_exclude_list(None) == []

    async def test_render_service_forwards_exclude_to_generate_cli_command(self, monkeypatch):
        from unittest.mock import AsyncMock

        from gpstitch.services import render_service as rs_mod
        from gpstitch.services.render_service import RenderService

        captured: dict = {}

        def fake_generate_cli_command(**kwargs):
            captured.update(kwargs)
            raise RuntimeError("stop before subprocess")

        monkeypatch.setattr(rs_mod, "generate_cli_command", fake_generate_cli_command)
        monkeypatch.setattr(rs_mod.job_manager, "append_job_log", AsyncMock())
        monkeypatch.setattr(rs_mod.job_manager, "update_job_status", AsyncMock())
        monkeypatch.setattr(rs_mod.job_manager, "get_next_pending_job", AsyncMock(return_value=None))

        service = RenderService()
        config = RenderJobConfig(
            session_id="s1",
            layout="default-1920x1080",
            output_file="/tmp/out.mp4",
            exclude=["moving_map", "journey_map"],
        )
        await service.start_render("job-1", config)

        assert captured["exclude"] == ["moving_map", "journey_map"]


class TestRenderPreviewExclude:
    """Verify render_preview applies exclude predicate to layout_from_xml."""

    def test_excluding_visible_widgets_changes_rendered_png(self):
        if not TEST_GPX.exists():
            pytest.skip(f"Test GPX not found: {TEST_GPX}")

        full_png, w1, h1 = render_preview(
            file_path=TEST_GPX,
            layout="default-1920x1080",
            frame_time_ms=5000,
        )
        excluded_png, w2, h2 = render_preview(
            file_path=TEST_GPX,
            layout="default-1920x1080",
            frame_time_ms=5000,
            exclude=["big_mph", "date_and_time", "gps_info", "altitude", "gradient"],
        )

        assert (w1, h1) == (1920, 1080)
        assert (w2, h2) == (1920, 1080)
        assert full_png[:8] == b"\x89PNG\r\n\x1a\n"
        assert excluded_png[:8] == b"\x89PNG\r\n\x1a\n"
        assert full_png != excluded_png

    def test_excluding_all_and_unknown_widgets_succeeds(self):
        if not TEST_GPX.exists():
            pytest.skip(f"Test GPX not found: {TEST_GPX}")

        layouts = {layout.name: layout for layout in get_available_layouts()}
        all_names = [c.name for c in layouts["default-1920x1080"].components] + ["nonexistent_widget"]
        png, width, height = render_preview(
            file_path=TEST_GPX,
            layout="default-1920x1080",
            frame_time_ms=5000,
            exclude=all_names,
        )

        assert (width, height) == (1920, 1080)
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
