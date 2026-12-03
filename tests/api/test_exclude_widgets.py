"""API tests for overlay widget exclusion (Issue #16)."""

import json
from unittest.mock import AsyncMock, patch

from gpstitch.services.job_manager import JobManager


class TestLayoutsComponentsAPI:
    """GET /api/layouts returns component trees for every layout."""

    async def test_layouts_include_components(self, async_client):
        response = await async_client.get("/api/layouts")
        assert response.status_code == 200
        layouts = {item["name"]: item for item in response.json()["layouts"]}

        assert "default-1920x1080" in layouts
        default_comps = layouts["default-1920x1080"]["components"]
        assert len(default_comps) == 12
        by_name = {c["name"]: c for c in default_comps}
        assert by_name["big_mph"] == {"name": "big_mph", "label": "Speed", "parent": None}
        assert by_name["gps-lock"] == {"name": "gps-lock", "label": "GPS Lock", "parent": "gps_info"}

        # Unnamed <translate> wrappers in 2688x1512 and moto_1080
        assert len(layouts["default-2688x1512"]["components"]) == 14
        assert [c["name"] for c in layouts["moto_1080"]["components"]] == ["metrics", "moving_map", "chart"]

        # Layout without named widgets
        assert layouts["example-2"]["components"] == []


class TestPreviewExcludeAPI:
    """POST /api/preview forwards exclude and validates invalid values."""

    async def test_preview_accepts_exclude(self, async_client, api_test_video):
        upload_resp = await async_client.post("/api/local-file", json={"file_path": str(api_test_video)})
        session_id = upload_resp.json()["session_id"]

        with patch("gpstitch.api.preview.render_preview", return_value=(b"\x89PNG\r\n\x1a\n", 1920, 1080)) as mock_rp:
            response = await async_client.post(
                "/api/preview",
                json={
                    "session_id": session_id,
                    "layout": "default-1920x1080",
                    "frame_time_ms": 1000,
                    "exclude": [" moving_map ", "gps-lock", "moving_map"],
                },
            )

        assert response.status_code == 200
        assert mock_rp.call_args.kwargs["exclude"] == ["moving_map", "gps-lock"]

    async def test_preview_rejects_invalid_exclude(self, async_client):
        response = await async_client.post(
            "/api/preview",
            json={
                "session_id": "any",
                "layout": "default-1920x1080",
                "exclude": ["--bad-flag"],
            },
        )
        assert response.status_code == 422

        response_ws = await async_client.post(
            "/api/preview",
            json={
                "session_id": "any",
                "layout": "default-1920x1080",
                "exclude": ["moving map"],
            },
        )
        assert response_ws.status_code == 422


class TestCommandExcludeAPI:
    """POST /api/command emits single --exclude flag and rejects invalid values."""

    async def test_command_includes_exclude(self, async_client, api_test_video):
        upload_resp = await async_client.post("/api/local-file", json={"file_path": str(api_test_video)})
        session_id = upload_resp.json()["session_id"]

        response = await async_client.post(
            "/api/command",
            json={
                "session_id": session_id,
                "layout": "default-1920x1080",
                "exclude": ["moving_map", "journey_map"],
            },
        )
        assert response.status_code == 200
        cmd = response.json()["command"]
        assert cmd.count("--exclude") == 1
        assert "--exclude moving_map journey_map" in cmd

    async def test_command_omits_exclude_when_empty(self, async_client, api_test_video):
        upload_resp = await async_client.post("/api/local-file", json={"file_path": str(api_test_video)})
        session_id = upload_resp.json()["session_id"]

        response = await async_client.post(
            "/api/command",
            json={"session_id": session_id, "layout": "default-1920x1080"},
        )
        assert response.status_code == 200
        assert "--exclude" not in response.json()["command"]

    async def test_command_rejects_invalid_exclude(self, async_client):
        response = await async_client.post(
            "/api/command",
            json={"session_id": "any", "layout": "default-1920x1080", "exclude": ["-flag"]},
        )
        assert response.status_code == 422


class TestRenderAndBatchExcludeAPI:
    """POST /api/render/start and /api/render/batch persist and validate exclude."""

    async def test_render_start_stores_exclude(self, async_client, api_test_video):
        upload_resp = await async_client.post("/api/local-file", json={"file_path": str(api_test_video)})
        session_id = upload_resp.json()["session_id"]

        with patch("gpstitch.api.render.render_service.start_render", new=AsyncMock()):
            response = await async_client.post(
                "/api/render/start",
                json={
                    "session_id": session_id,
                    "layout": "default-1920x1080",
                    "output_file": "/tmp/exclude_out.mp4",
                    "exclude": ["moving_map", "gps-lock"],
                },
            )

        assert response.status_code == 200

        from gpstitch.services.job_manager import job_manager

        job = await job_manager.get_job(response.json()["job_id"])
        assert job is not None
        assert job.config.exclude == ["moving_map", "gps-lock"]

    async def test_render_start_rejects_invalid_exclude(self, async_client):
        response = await async_client.post(
            "/api/render/start",
            json={
                "session_id": "any",
                "layout": "default-1920x1080",
                "exclude": ["bad widget"],
            },
        )
        assert response.status_code == 422

    async def test_batch_render_stores_exclude(self, async_client, api_test_video):
        with patch("gpstitch.api.render.render_service.start_render", new=AsyncMock()):
            response = await async_client.post(
                "/api/render/batch",
                json={
                    "files": [{"video_path": str(api_test_video)}],
                    "layout": "default-1920x1080",
                    "exclude": ["journey_map", "big_mph"],
                },
            )

        assert response.status_code == 200
        job_ids = response.json()["job_ids"]
        assert len(job_ids) == 1

        from gpstitch.services.job_manager import job_manager

        job = await job_manager.get_job(job_ids[0])
        assert job is not None
        assert job.config.exclude == ["journey_map", "big_mph"]

    async def test_batch_render_rejects_invalid_exclude(self, async_client, api_test_video):
        response = await async_client.post(
            "/api/render/batch",
            json={
                "files": [{"video_path": str(api_test_video)}],
                "layout": "default-1920x1080",
                "exclude": ["--inject"],
            },
        )
        assert response.status_code == 422

    async def test_job_manager_loads_legacy_job_json_without_exclude(self, tmp_path):
        legacy_job = {
            "id": "legacy-job-1",
            "type": "render",
            "status": "completed",
            "config": {
                "session_id": "s1",
                "layout": "default-1920x1080",
                "output_file": "/tmp/out.mp4",
            },
            "created_at": "2026-01-01T00:00:00Z",
        }
        (tmp_path / "legacy-job-1.json").write_text(json.dumps(legacy_job), encoding="utf-8")

        manager = JobManager(state_dir=tmp_path)
        job = await manager.get_job("legacy-job-1")
        assert job is not None
        assert job.config.exclude == []
