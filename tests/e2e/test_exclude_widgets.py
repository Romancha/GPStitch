"""E2E tests for Quick Mode overlay widget exclusion (Issue #16)."""

import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, Route, expect

GOPRO_VIDEO = Path(__file__).parent.parent / "fixtures" / "videos" / "raw_gopro_with_telemetry.MP4"
TEST_GPX = Path(__file__).parent.parent / "fixtures" / "videos" / "hiking_activity.gpx"
_PREVIEW_TIMEOUT_MS = 15_000


def _quick_config(page: Page) -> dict:
    return page.evaluate("() => JSON.parse(localStorage.getItem('gopro_unified_quick_config') || '{}')")


def _generated_command(page: Page) -> str:
    page.locator("#btn-generate-cmd").click()
    modal = page.locator("#command-modal")
    expect(modal).to_have_class(re.compile(r"visible"), timeout=5000)
    command = page.locator("#command-output").text_content() or ""
    modal.locator("[data-close-modal]").click()
    expect(modal).not_to_have_class(re.compile(r"visible"))
    return command


def _widget_row(page: Page, name: str):
    return page.locator(f'.widget-exclude-option[data-widget-name="{name}"]')


@pytest.mark.e2e
class TestWidgetExcludePicker:
    """UI and integration behavior of the Overlay Widgets picker in Quick Mode."""

    def test_default_state_and_nested_hierarchy(self, app_page: Page):
        trigger = app_page.locator("#exclude-widgets-trigger")
        popover = app_page.locator("#exclude-widgets-popover")

        expect(trigger).to_be_visible()
        expect(trigger).to_be_enabled()
        expect(trigger).to_have_text("All shown")
        expect(popover).to_be_hidden()

        trigger.click()
        expect(popover).to_be_visible()

        # default-1920x1080 has 12 named components
        options = app_page.locator(".widget-exclude-option")
        expect(options).to_have_count(12)
        expect(app_page.locator("#exclude-widgets-reset")).to_be_disabled()

        # Nested gps-lock is indented under gps_info
        gps_info_row = _widget_row(app_page, "gps_info")
        gps_lock_row = _widget_row(app_page, "gps-lock")
        expect(gps_lock_row).to_have_class(re.compile(r"is-child"))
        expect(gps_lock_row).to_have_attribute("data-parent", "gps_info")
        expect(gps_lock_row.locator("input")).to_be_checked()

        # Unchecking parent marks child hidden-by-parent while preserving child's own checked state
        gps_info_row.locator("input").uncheck()
        expect(popover).to_be_visible()  # stays open for multi-toggle
        expect(gps_lock_row).to_have_class(re.compile(r"hidden-by-parent"))
        expect(gps_lock_row.locator("input")).to_be_checked()
        expect(trigger).to_have_text("1 hidden")

        # Re-checking parent removes hidden-by-parent
        gps_info_row.locator("input").check()
        expect(gps_lock_row).not_to_have_class(re.compile(r"hidden-by-parent"))
        expect(trigger).to_have_text("All shown")

        # Escape closes the popover
        app_page.keyboard.press("Escape")
        expect(popover).to_be_hidden()

    def test_toggle_persists_across_reload_updates_preview_and_show_all(self, app_page: Page):
        if not TEST_GPX.exists():
            pytest.skip("Test fixture not found")

        app_page.locator("#video-path-input").fill(str(TEST_GPX))
        with app_page.expect_response("**/api/preview", timeout=_PREVIEW_TIMEOUT_MS) as initial_resp:
            app_page.locator("#video-load-btn").click()
        assert initial_resp.value.ok
        expect(app_page.locator("#file-context")).to_be_visible()

        trigger = app_page.locator("#exclude-widgets-trigger")
        trigger.click()

        # Hide two widgets and confirm preview request carries exclude and returns 200 OK
        with app_page.expect_response("**/api/preview", timeout=_PREVIEW_TIMEOUT_MS) as preview_resp:
            _widget_row(app_page, "moving_map").locator("input").uncheck()
            _widget_row(app_page, "journey_map").locator("input").uncheck()
        assert preview_resp.value.ok
        assert preview_resp.value.request.post_data_json["exclude"] == ["moving_map", "journey_map"]

        expect(trigger).to_have_text("2 hidden")
        assert _quick_config(app_page)["exclude"] == ["moving_map", "journey_map"]

        # Survives page reload
        app_page.reload()
        app_page.wait_for_load_state("networkidle")
        expect(trigger).to_have_text("2 hidden")

        # Show all clears active layout exclusions
        trigger.click()
        reset_btn = app_page.locator("#exclude-widgets-reset")
        expect(reset_btn).to_be_enabled()
        reset_btn.click()
        expect(trigger).to_have_text("All shown")
        assert _quick_config(app_page)["exclude"] == []

    def test_layout_switching_filters_command_and_handles_example_2(self, app_page: Page):
        if not GOPRO_VIDEO.exists():
            pytest.skip("Test fixture not found")

        # Allow selecting example-2 even when pycairo is not installed in the test environment,
        # while keeping its real components=[] list from GET /api/layouts.
        def allow_example_2(route: Route):
            response = route.fetch()
            payload = response.json()
            for layout in payload.get("layouts", []):
                if layout.get("name") == "example-2":
                    layout["requires_cairo"] = False
            route.fulfill(response=response, body=json.dumps(payload))

        app_page.route("**/api/layouts", allow_example_2)
        app_page.reload()
        app_page.wait_for_load_state("networkidle")

        app_page.locator("#auto-preview").uncheck()
        app_page.locator("#video-path-input").fill(str(GOPRO_VIDEO))
        app_page.locator("#video-load-btn").click()
        expect(app_page.locator("#file-context")).to_be_visible()

        layout_select = app_page.locator("#layout-select")
        trigger = app_page.locator("#exclude-widgets-trigger")

        # Select default-1920x1080 and exclude big_mph + moving_map
        layout_select.select_option("default-1920x1080")
        trigger.click()
        _widget_row(app_page, "big_mph").locator("input").uncheck()
        _widget_row(app_page, "moving_map").locator("input").uncheck()
        app_page.keyboard.press("Escape")
        expect(trigger).to_have_text("2 hidden")

        # Switch to default-3840x2160: both exist -> both excluded in command
        layout_select.select_option("default-3840x2160")
        expect(trigger).to_have_text("2 hidden")
        cmd_4k = _generated_command(app_page)
        assert "--exclude big_mph moving_map" in cmd_4k

        # Switch to dji-drone-1920x1080: has moving_map, does NOT have big_mph
        layout_select.select_option("dji-drone-1920x1080")
        expect(trigger).to_have_text("1 hidden")
        cmd_dji = _generated_command(app_page)
        assert "--exclude moving_map" in cmd_dji
        assert "big_mph" not in cmd_dji

        # Show all in dji-drone only clears moving_map, keeping big_mph for default-*
        trigger.click()
        app_page.locator("#exclude-widgets-reset").click()
        app_page.keyboard.press("Escape")
        expect(trigger).to_have_text("All shown")

        layout_select.select_option("default-1920x1080")
        expect(trigger).to_have_text("1 hidden")
        assert _quick_config(app_page)["exclude"] == ["big_mph"]

        # Switch to example-2 (0 named widgets): trigger disabled
        layout_select.select_option("example-2")
        expect(trigger).to_be_disabled()
        expect(trigger).to_have_text("No selectable widgets")
        assert "--exclude" not in _generated_command(app_page)

    def test_auto_select_layout_updates_components_and_preserves_exclusions(self, app_page: Page):
        if not GOPRO_VIDEO.exists():
            pytest.skip("Test fixture not found")

        # Start on default-2688x1512 (14 widgets, includes date_date + moving_map)
        layout_select = app_page.locator("#layout-select")
        trigger = app_page.locator("#exclude-widgets-trigger")

        layout_select.select_option("default-2688x1512")
        trigger.click()
        expect(app_page.locator(".widget-exclude-option")).to_have_count(14)
        _widget_row(app_page, "date_date").locator("input").uncheck()
        _widget_row(app_page, "moving_map").locator("input").uncheck()
        app_page.keyboard.press("Escape")
        expect(trigger).to_have_text("2 hidden")

        # Preserve real ffprobe metadata when available; fall back to the fixture's
        # known 4K metadata only if ffprobe is absent in the test environment.
        def ensure_4k_metadata(route: Route):
            response = route.fetch()
            data = response.json()
            files = data.get("files") or []
            if files and not files[0].get("video_metadata"):
                files[0]["video_metadata"] = {
                    "width": 3840,
                    "height": 2160,
                    "duration_seconds": 10.0,
                    "frame_rate": 25.0,
                    "has_gps": True,
                }
                route.fulfill(response=response, body=json.dumps(data))
            else:
                route.fulfill(response=response)

        app_page.route("**/api/local-file", ensure_4k_metadata)

        # Loading 4K video triggers _autoSelectLayoutForVideo -> default-3840x2160 (12 widgets, no date_date)
        app_page.locator("#video-path-input").fill(str(GOPRO_VIDEO))
        with app_page.expect_request("**/api/preview", timeout=_PREVIEW_TIMEOUT_MS) as preview_req:
            app_page.locator("#video-load-btn").click()

        expect(layout_select).to_have_value("default-3840x2160")
        expect(trigger).to_be_enabled()
        expect(trigger).to_have_text("1 hidden")
        trigger.click()
        expect(app_page.locator(".widget-exclude-option")).to_have_count(12)
        assert preview_req.value.post_data_json["layout"] == "default-3840x2160"
        assert preview_req.value.post_data_json["exclude"] == ["moving_map"]
        # date_date remains preserved in global localStorage for default-2688x1512
        assert _quick_config(app_page)["exclude"] == ["date_date", "moving_map"]

    def test_hidden_in_advanced_mode_and_excluded_not_sent(self, app_page: Page):
        if not GOPRO_VIDEO.exists():
            pytest.skip("Test fixture not found")

        app_page.locator("#auto-preview").uncheck()
        app_page.locator("#video-path-input").fill(str(GOPRO_VIDEO))
        app_page.locator("#video-load-btn").click()
        expect(app_page.locator("#file-context")).to_be_visible()

        trigger = app_page.locator("#exclude-widgets-trigger")
        popover = app_page.locator("#exclude-widgets-popover")
        group = app_page.locator("#exclude-widgets-group")

        # Hide moving_map and leave popover open before switching to Advanced Mode
        trigger.click()
        _widget_row(app_page, "moving_map").locator("input").uncheck()
        expect(popover).to_be_visible()

        # Verify Quick Mode render/batch requests carry exclude
        quick_bodies: dict[str, dict] = {}

        def capture_quick(route: Route):
            quick_bodies[route.request.url.rsplit("/", 1)[-1]] = route.request.post_data_json
            route.fulfill(status=500, content_type="application/json", body=json.dumps({"detail": "stopped"}))

        app_page.route("**/api/render/start", capture_quick)
        app_page.route("**/api/render/batch", capture_quick)
        app_page.evaluate(
            """async () => {
                await window.app.renderModal.startRender({ output_file: '/tmp/quick_ex_out.mp4' });
                await window.app.batchRenderModal._executeBatchRender([{ video_path: '/tmp/quick_ex.mp4' }])
                    .catch(() => {});
            }"""
        )
        assert quick_bodies["start"]["exclude"] == ["moving_map"]
        assert quick_bodies["batch"]["exclude"] == ["moving_map"]

        # Switch to Advanced Mode: group hidden, popover closed
        app_page.locator("#mode-advanced").click()
        expect(popover).to_be_hidden()
        app_page.locator('.panel-tab[data-tab="config"]').click()
        expect(group).to_be_hidden()

        # Select a predefined template in Advanced Mode and verify Get Command has NO --exclude
        template_select = app_page.locator("#template-select")
        expect(template_select.locator('option[value="predefined:default-1920x1080"]')).to_be_attached(timeout=10000)
        template_select.select_option("predefined:default-1920x1080")
        assert "--exclude" not in _generated_command(app_page)

        # Render and batch requests in Advanced Mode must send empty exclude
        adv_bodies: dict[str, dict] = {}

        def capture_adv(route: Route):
            adv_bodies[route.request.url.rsplit("/", 1)[-1]] = route.request.post_data_json
            route.fulfill(status=500, content_type="application/json", body=json.dumps({"detail": "stopped"}))

        app_page.unroute("**/api/render/start")
        app_page.unroute("**/api/render/batch")
        app_page.route("**/api/render/start", capture_adv)
        app_page.route("**/api/render/batch", capture_adv)
        app_page.evaluate(
            """async () => {
                await window.app.renderModal.startRender({
                    layout: 'default-1920x1080',
                    output_file: '/tmp/adv_ex_out.mp4'
                });
                await window.app.batchRenderModal._executeBatchRender([{ video_path: '/tmp/adv_ex.mp4' }])
                    .catch(() => {});
            }"""
        )
        assert adv_bodies["start"]["exclude"] == []
        assert adv_bodies["batch"]["exclude"] == []
