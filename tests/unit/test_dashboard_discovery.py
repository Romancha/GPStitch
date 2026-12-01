"""Tests for locating the installed gopro-dashboard.py script."""

from importlib.metadata import PathDistribution

import pytest

from gpstitch.scripts import gopro_dashboard_wrapper as wrapper


@pytest.fixture
def python_dir(tmp_path, monkeypatch):
    # Isolate all lookup locations from the checkout and the test environment.
    project = tmp_path / "project"
    monkeypatch.setattr(wrapper, "__file__", str(project / "src/gpstitch/scripts/gopro_dashboard_wrapper.py"))
    python_dir = tmp_path / "Python"
    monkeypatch.setattr(wrapper.sys, "executable", str(python_dir / "python.exe"))
    monkeypatch.setattr(wrapper.shutil, "which", lambda _: None)
    monkeypatch.setattr(wrapper.metadata, "files", lambda _: None)
    return python_dir


@pytest.mark.parametrize("subdir", [".", "Scripts"])
def test_finds_dashboard_in_python_installation(python_dir, subdir):
    script = python_dir / subdir / "gopro-dashboard.py"
    script.parent.mkdir(parents=True)
    script.touch()

    assert wrapper.find_gopro_dashboard() == script


@pytest.mark.parametrize(("scripts_dir", "sep"), [("Scripts", "/"), ("Scripts", "\\"), ("bin", "/")])
def test_finds_dashboard_recorded_by_user_install(python_dir, tmp_path, monkeypatch, scripts_dir, sep):
    user_dir = tmp_path / "user install"
    dist_info = user_dir / "site-packages" / "gopro_overlay-0.129.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "RECORD").write_text(f"..{sep}{scripts_dir}{sep}gopro-dashboard.py,,\n", encoding="utf-8")
    script = user_dir / scripts_dir / "gopro-dashboard.py"
    script.parent.mkdir()
    script.touch()
    distribution = PathDistribution(dist_info)
    if sep == "\\":
        # Emulate Windows interpreting both separators when locating the file,
        # without changing the POSIX PackagePath returned by importlib.metadata.
        monkeypatch.setattr(distribution, "locate_file", lambda entry: dist_info.parent / str(entry).replace("\\", "/"))
    monkeypatch.setattr(wrapper.metadata, "files", lambda _: distribution.files)

    assert wrapper.find_gopro_dashboard() == script.resolve()

    # An uninstalled or moved script can leave a stale RECORD entry.
    script.unlink()
    assert wrapper.find_gopro_dashboard() is None


@pytest.mark.parametrize(
    "record",
    [b"\xff", b"gopro-dashboard.py,,invalid-size\n", b"gopro-dashboard.py,,,extra-column\n"],
    ids=["invalid-utf8", "invalid-size", "extra-column"],
)
def test_falls_back_to_adjacent_script_when_record_is_corrupt(python_dir, tmp_path, monkeypatch, record):
    dist_info = tmp_path / "gopro_overlay-0.129.0.dist-info"
    dist_info.mkdir()
    (dist_info / "RECORD").write_bytes(record)
    monkeypatch.setattr(wrapper.metadata, "files", lambda _: PathDistribution(dist_info).files)
    python_dir.mkdir()
    script = python_dir / "gopro-dashboard.py"
    script.touch()

    assert wrapper.find_gopro_dashboard() == script


def test_falls_back_to_path_without_gopro_overlay_metadata(python_dir, tmp_path, monkeypatch):
    def missing_package(name):
        raise wrapper.metadata.PackageNotFoundError(name)

    script = tmp_path / "bin" / "gopro-dashboard.py"
    monkeypatch.setattr(wrapper.metadata, "files", missing_package)
    monkeypatch.setattr(wrapper.shutil, "which", {"gopro-dashboard.py": str(script)}.get)

    assert wrapper.find_gopro_dashboard() == script


def test_not_found(python_dir):
    assert wrapper.find_gopro_dashboard() is None
