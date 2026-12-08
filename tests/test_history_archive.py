import csv
import json
import os
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from vrm_logger import config, history
from vrm_logger.archive import _find_git, archive_and_commit, archive_session, commit_archive
from vrm_logger.history import (
    AxisStats,
    load_session,
    scan_sessions,
    session_from_manifest,
    session_report,
    summarize,
)
from vrm_logger.session_manifest import file_sha256, write_vrm_output_manifest


START = datetime(2026, 12, 8, 18, tzinfo=timezone.utc).timestamp()
HEADER = (
    "time_s", "datetime_local", "x_volts", "y_volts", "z_volts",
    "x_baseline_v", "y_baseline_v", "z_baseline_v",
    "x_display", "y_display", "z_display", "display_unit",
)


def write_rows(path, start, samples, *, append=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if append else "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        if not append:
            writer.writerow(HEADER)
        for elapsed, x in samples:
            local = datetime.fromtimestamp(start + elapsed).isoformat(sep=" ", timespec="milliseconds")
            writer.writerow((elapsed, local, x, 2, 3, 1, 2, 3, x - 1, 0, 0, "Volts"))


def finalize(path, session_id, start, count, *, mode="new", duration=3600, provenance="live_hardware"):
    return write_vrm_output_manifest(
        path, session_id=session_id, session_start_epoch=start, session_end_epoch=start + duration,
        outcome="operator_stopped", row_count=count, write_mode=mode, interval_s=1,
        spacing_mode="Linear", display_unit="Volts", baseline_volts=(1, 2, 3),
        calibration={"x": -3.41, "range_factor": 1e-5}, device_port="COM3", provenance=provenance,
    )


def test_scan_orders_sessions_and_skips_simulated(tmp_path):
    reopened = tmp_path / "log.csv"
    write_rows(reopened, START, [(1, 1)])
    finalize(reopened, "older", START, 1)
    newest = tmp_path / "nested" / "log.csv"
    write_rows(newest, START + 7200, [(1, 1)])
    finalize(newest, "newer", START + 7200, 1)
    simulated = tmp_path / "nested" / "SIMULATED" / "sim.csv"
    write_rows(simulated, START + 10800, [(1, 1)])
    finalize(simulated, "sim", START + 10800, 1, provenance="simulated")

    assert [item.session_id for item in scan_sessions(tmp_path)] == ["newer", "older"]
    assert [item.session_id for item in scan_sessions(tmp_path, include_simulated=True)] == ["sim", "newer", "older"]


def test_scan_reports_open_and_unreadable_files(tmp_path):
    live = tmp_path / "running.csv"
    write_rows(live, START, [(1, 1)])
    os.utime(live, (START, START))
    broken = tmp_path / "bad.csv"
    write_rows(broken, START, [(1, 1)])
    with broken.open("ab") as handle:
        handle.write(b"2,broken\n")
    wrong_json = tmp_path / "file.with.dots.csv"
    write_rows(wrong_json, START, [(1, 1)])
    sidecar = tmp_path / "file.with.dots.bad-id.vrm.json"
    sidecar.write_text("{", encoding="utf-8")
    missing = tmp_path / "missing.csv"
    write_rows(missing, START, [(1, 1)])
    orphan = finalize(missing, "orphan", START, 1)
    missing.unlink()

    items = {item.path.name: item for item in scan_sessions(tmp_path)}
    assert set(items) == {live.name, broken.name, wrong_json.name, orphan.name}
    assert items[live.name].status == "open/interrupted"
    assert items[live.name].row_count == 1
    assert load_session(items[live.name]).checksum_status == "unavailable"
    for name in (broken.name, wrong_json.name, orphan.name):
        assert items[name].status == "unreadable"
        assert items[name].reason
        with pytest.raises(ValueError, match="."):
            load_session(items[name])


def test_load_appended_sessions_and_summarize(tmp_path):
    path = tmp_path / "shared.csv"
    write_rows(path, START, [(0, 1), (1800, 2), (3600, 3)])
    finalize(path, "first", START, 3)
    start = START + 3600
    write_rows(path, start, [(0, 8), (1, 9)], append=True)
    second_sidecar = finalize(path, "second", start, 2, mode="append")

    second, first = scan_sessions(tmp_path)
    assert second.csv_path == first.csv_path == path
    assert second.session_id == "second"
    first_data = load_session(first)
    assert [row["x_volts"] for row in first_data.rows] == [1, 2, 3]
    assert first_data.checksum_status == "verified (appended since session)"
    second_data = load_session(second)
    assert [row["x_volts"] for row in second_data.rows] == [8, 9]
    assert second_data.checksum_status == "verified"
    report = session_report(first_data)
    assert (report.session_id, report.csv_path, report.manifest_path) == ("first", path, first.manifest_path)
    assert (report.status, report.outcome, report.reason) == ("operator_stopped", "operator_stopped", "")
    assert report.start_utc == datetime.fromtimestamp(START, timezone.utc)
    assert report.end_utc == datetime.fromtimestamp(start, timezone.utc)
    assert (report.duration_s, report.sample_count, report.mean_interval_s) == (3600, 3, 1800)
    assert (report.interval_s, report.spacing_mode, report.display_unit) == (1, "Linear", "Volts")
    assert (report.provenance_kind, report.port) == ("live_hardware", "COM3")
    assert report.provenance_statement == first.manifest["provenance"]["statement"]
    assert report.calibration == {"x": -3.41, "range_factor": 1e-5}
    assert (report.checksum_status, report.write_mode) == ("verified (appended since session)", "new")
    assert report.error is None and report.notes == ()
    x, y, z = report.axes
    assert (x.axis, x.baseline_v, x.mean_v) == ("x", 1, 2)
    assert x.std_v == pytest.approx(0.816497)
    assert (x.drift_v_per_h, x.change_from_baseline_v) == (2, 2)
    assert (x.first_v, x.last_v, x.min_v, x.max_v) == (1, 3, 1, 3)
    assert y == AxisStats("y", 2, 2, 0, 0, 0, 2, 2, 2, 2)
    assert z == AxisStats("z", 3, 3, 0, 0, 0, 3, 3, 3, 3)
    appended = session_report(second_data)
    assert (appended.write_mode, appended.mean_interval_s, appended.axes[0].mean_v) == ("append", 1, 8.5)
    description = summarize(first_data)
    for line in (
        "Duration: 3600 s", "Sample count: 3", "Mean interval: 1800 s",
        "Baseline: X 1 V, Y 2 V, Z 3 V",
        "X: mean 2 V, std (noise) 0.816497 V, drift +2 V/h, total change from baseline +2 V",
        "Y: mean 2 V, std (noise) 0 V, drift +0 V/h, total change from baseline +0 V",
        "Outcome: operator_stopped", "Provenance: live_hardware", "Port: COM3",
        "Calibration: range_factor=1e-05, x=-3.41", "Checksum: verified (appended since session)",
        f"File: {path}",
    ):
        assert line in description.splitlines()

    # With no byte authentication available, the shared boundary still belongs
    # to the correct session because local timestamps are matched with time_s.
    manifest = json.loads(second_sidecar.read_text(encoding="utf-8"))
    manifest["output_sha256"] = ""
    second_sidecar.write_text(json.dumps(manifest), encoding="utf-8")
    tail, second, first = scan_sessions(tmp_path)
    assert (tail.status, second.session_id, first.session_id) == ("open/interrupted", "second", "first")
    assert [row["x_volts"] for row in load_session(second).rows] == [8, 9]
    assert [row["x_volts"] for row in load_session(tail).rows] == [8, 9]


@pytest.mark.parametrize("torn", [False, True])
def test_open_append_uses_latest_verified_boundary(tmp_path, torn):
    path = tmp_path / "shared.csv"
    write_rows(path, START, [(1, 1), (2, 2)])
    finalize(path, "first", START, 2)
    write_rows(path, START + 3600, [(1, 3), (2, 4)], append=True)
    finalize(path, "second", START + 3600, 2, mode="append")
    write_rows(path, START + 7200, [(1, 5), (2, 6), (3, 7)], append=True)
    if torn:
        with path.open("ab") as handle:
            handle.write(b"4.0,2026-12-08 12:00:04.000,0.1")

    tail, second, first = scan_sessions(tmp_path)
    assert (second.session_id, first.session_id) == ("second", "first")
    assert tail.status == "open/interrupted"
    assert tail.csv_path == path and tail.manifest_path is None
    assert tail.row_count == 3
    data = load_session(tail)
    assert data.checksum_status == "unavailable"
    assert [row["x_volts"] for row in data.rows] == [5, 6, 7]
    assert ("Last partial row ignored" in tail.reason) == torn
    assert ("Last partial row ignored" in summarize(data)) == torn
    with pytest.raises(ValueError, match="open/interrupted"):
        archive_session(tail, tmp_path / "archive")
    assert not (tmp_path / "archive").exists()


def test_open_csv_ignores_one_torn_final_line(tmp_path):
    path = tmp_path / "open.csv"
    write_rows(path, START, [(1, 1), (2, 2), (3, 3)])
    with path.open("ab") as handle:
        handle.write(b"4.0,2026-12-08 12:00:04.000,0.1")

    (record,) = scan_sessions(tmp_path)
    assert record.status == "open/interrupted"
    assert record.row_count == 3
    assert "Last partial row ignored" in record.reason
    data = load_session(record)
    assert [row["x_volts"] for row in data.rows] == [1, 2, 3]
    assert "Last partial row ignored" in summarize(data)
    report = session_report(data)
    assert report.status == report.outcome == "open/interrupted"
    assert report.session_id is report.manifest_path is report.start_utc is report.end_utc is None
    assert report.interval_s is report.spacing_mode is report.write_mode is report.error is None
    assert report.provenance_kind is report.provenance_statement is report.port is None
    assert report.calibration == {} and report.checksum_status == "unavailable"
    assert report.display_unit == "Volts"
    assert (report.duration_s, report.sample_count, report.mean_interval_s) == (2, 3, 1)
    assert report.axes[0].baseline_v == 1
    assert report.notes == ("Last partial row ignored",)


@pytest.mark.parametrize("closed", [False, True])
def test_session_report_with_no_rows(tmp_path, closed):
    path = tmp_path / "empty.csv"
    write_rows(path, START, [])
    if closed:
        finalize(path, "empty", START, 0)
    (record,) = scan_sessions(tmp_path)
    data = load_session(record)
    report = session_report(data)
    assert report.sample_count == 0 and report.mean_interval_s is None
    assert report.duration_s == (3600 if closed else 0)
    baselines = (1, 2, 3) if closed else (None, None, None)
    assert report.axes == tuple(AxisStats(axis, baseline) for axis, baseline in zip("xyz", baselines))
    baseline_line = "Baseline: X 1 V, Y 2 V, Z 3 V" if closed else "Baseline: unavailable"
    lines = summarize(data).splitlines()
    assert lines[1:4] == ["Sample count: 0", "Mean interval: unavailable", baseline_line]
    assert all(not line.startswith(("X:", "Y:", "Z:")) for line in lines)


@pytest.mark.parametrize("closed", [False, True])
def test_unterminated_rows_distinguish_complete_open_data_and_corrupt_closed_data(tmp_path, closed):
    path = tmp_path / "log.csv"
    write_rows(path, START, [(1, 1)])
    if closed:
        with path.open("ab") as handle:
            handle.write(b"2.0,incomplete")
        finalize(path, "closed", START, 1)
        (record,) = scan_sessions(tmp_path)
        assert record.status == "unreadable"
    else:
        path.write_bytes(path.read_bytes().rstrip(b"\r\n"))
        (record,) = scan_sessions(tmp_path)
        assert record.status == "open/interrupted"
        assert record.row_count == 1 and not record.reason
        assert len(load_session(record).rows) == 1


@pytest.mark.parametrize("append", [False, True])
def test_open_csv_reports_malformed_nonfinal_row(tmp_path, append):
    path = tmp_path / "corrupt.csv"
    write_rows(path, START, [(1, 1)])
    if append:
        finalize(path, "closed", START, 1)
    with path.open("ab") as handle:
        handle.write(b'2.0,"broken\r\n')
    write_rows(path, START + 7200, [(3, 3)], append=True)
    path.write_bytes(path.read_bytes().rstrip(b"\r\n"))

    records = scan_sessions(tmp_path)
    (broken,) = [record for record in records if record.manifest_path is None]
    assert broken.status == "unreadable"
    assert "Invalid CSV row" in broken.reason
    with pytest.raises(ValueError, match="Invalid CSV row"):
        load_session(broken)


def test_archive_append_snapshot_checksum_and_idempotency(tmp_path):
    path = tmp_path / "data" / "shared.csv"
    write_rows(path, START, [(1, 1)])
    first_manifest = finalize(path, "first-12345", START, 1)
    closed_bytes = path.read_bytes()
    write_rows(path, START + 7200, [(1, 9)], append=True)
    finalize(path, "second", START + 7200, 1, mode="append")
    source_bytes = path.read_bytes()
    second, first = scan_sessions(path.parent)
    archive_dir = tmp_path / "archive"

    target = archive_session(first, archive_dir)
    assert target.relative_to(archive_dir) == Path("2026/12/vrm-20261208-1800-first-12.csv")
    assert target.read_bytes() == closed_bytes
    assert file_sha256(target) == first.manifest["output_sha256"]
    assert target.with_suffix(".vrm.json").read_bytes() == first_manifest.read_bytes()
    assert path.read_bytes() == source_bytes
    first_mtime = target.stat().st_mtime_ns
    assert archive_session(first, archive_dir) == target
    assert first_mtime == target.stat().st_mtime_ns

    archive_session(second, archive_dir)
    saved_second, saved_first = scan_sessions(archive_dir)
    assert load_session(saved_first).checksum_status == "verified"
    assert [row["x_volts"] for row in load_session(saved_second).rows] == [9]
    target.write_bytes(b"different")
    with pytest.raises(FileExistsError):
        archive_session(first, archive_dir)


def test_archive_refuses_open_and_checksum_mismatch(tmp_path):
    path = tmp_path / "data" / "test.csv"
    archive_dir = tmp_path / "archive"
    write_rows(path, START, [(1, 1)])
    with pytest.raises(ValueError, match="open/interrupted"):
        archive_session(scan_sessions(path.parent)[0], archive_dir)
    finalize(path, "changed", START, 1)
    write_rows(path, START, [(1, 9)])
    record = scan_sessions(path.parent)[0]
    assert load_session(record).checksum_status == "mismatch"
    with pytest.raises(ValueError, match="checksum"):
        archive_session(record, archive_dir)
    assert not list(archive_dir.rglob("*.csv"))
    assert not list(archive_dir.rglob("*.vrm.json"))


def test_interrupted_append_preserves_verified_history(tmp_path):
    path = tmp_path / "shared.csv"
    write_rows(path, START, [(1, 1)])
    finalize(path, "closed", START, 1)
    snapshot = path.read_bytes()
    with path.open("ab") as handle:
        handle.write(b"1.0,interrupted")

    (closed,) = scan_sessions(tmp_path)
    assert closed.status == "operator_stopped"
    assert load_session(closed).checksum_status == "verified (appended since session)"
    assert archive_session(closed, tmp_path / "archive").read_bytes() == snapshot


def test_commit_archive_outside_repo(tmp_path):
    assert commit_archive(tmp_path, "Outside Git") is None


def test_session_from_manifest_pairs_one_file_without_scanning(tmp_path, monkeypatch):
    source = tmp_path / "runs.with.dots" / "log.CSV"
    write_rows(source, START, [(1, 1)])
    manifest = finalize(source, "a1b2c3d4-part2", START, 1)
    archived = archive_session(scan_sessions(source.parent)[0], tmp_path / "archive")

    def unexpected_scan(*args, **kwargs):
        pytest.fail("Single-manifest lookup must not scan the folder or parse the CSV")

    with monkeypatch.context() as patch:
        patch.setattr(history.os, "walk", unexpected_scan)
        patch.setattr(history, "_csv_rows", unexpected_scan)
        session = session_from_manifest(manifest)
        assert (session.csv_path, session.manifest_path, session.row_count) == (source, manifest, 1)
        assert session_from_manifest(archived.with_suffix(".vrm.json")).csv_path == archived


@pytest.mark.parametrize(("provenance", "count", "reason"), [
    ("simulated", 1, "simulated provenance"),
    ("live_hardware", 0, "zero rows"),
])
def test_auto_archive_skips_ineligible_manifests(tmp_path, provenance, count, reason):
    source = tmp_path / "run.csv"
    write_rows(source, START, [(1, 1)][:count])
    manifest = finalize(source, "skip-me", START, count, provenance=provenance)
    archive_dir = tmp_path / "archive"
    assert reason in archive_and_commit(manifest, archive_dir)
    assert not archive_dir.exists()


def test_auto_archive_skips_empty_archive_dir(tmp_path):
    result = archive_and_commit(tmp_path / "absent.vrm.json", "")
    assert "skipped" in result and "directory is empty" in result


def test_auto_archive_reports_checksum_failure_without_changing_source(tmp_path):
    source = tmp_path / "run.csv"
    write_rows(source, START, [(1, 1)])
    manifest = finalize(source, "changed", START, 1)
    write_rows(source, START, [(1, 9)])
    original_source, original_manifest = source.read_bytes(), manifest.read_bytes()
    archive_dir = tmp_path / "archive"

    result = archive_and_commit(manifest, archive_dir)

    assert "auto-archive failed" in result and "checksum" in result
    assert (source.read_bytes(), manifest.read_bytes()) == (original_source, original_manifest)
    assert not list(archive_dir.rglob("*.csv"))


def test_commit_archive_only_commits_archive_pairs(tmp_path):
    git = _find_git()
    if git is None:
        pytest.skip("Git is unavailable")

    def run(*args):
        return subprocess.run([git, *args], cwd=tmp_path, capture_output=True, text=True, check=True).stdout.strip()

    run("init")
    run("config", "user.email", "vrm-test@example.invalid")
    run("config", "user.name", "VRM Test")
    run("config", "commit.gpgsign", "false")
    run("config", "core.autocrlf", "true")
    unrelated = tmp_path / "unrelated.txt"
    unrelated.write_text("staged", encoding="utf-8")
    run("add", "unrelated.txt")
    source = tmp_path / "input" / "run.csv"
    write_rows(source, START, [(1, 1)])
    finalize(source, "archive", START, 1)
    archive_dir = tmp_path / "logs with spaces"
    target = archive_session(scan_sessions(source.parent)[0], archive_dir)
    (archive_dir / "other.csv").write_text("unrelated", encoding="utf-8")

    first_commit = commit_archive(archive_dir, "Archive VRM")
    assert first_commit == run("rev-parse", "HEAD")
    archived = run("ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert set(archived) == {target.relative_to(tmp_path).as_posix(), target.with_suffix(".vrm.json").relative_to(tmp_path).as_posix()}
    blob = subprocess.check_output([git, "show", f"HEAD:{target.relative_to(tmp_path).as_posix()}"], cwd=tmp_path)
    assert blob == target.read_bytes()
    assert run("diff", "--cached", "--name-only") == "unrelated.txt"
    assert commit_archive(archive_dir, "No new logs") is None

    write_rows(source, START + 7200, [(1, 2)], append=True)
    manifest = finalize(source, "a1b2c3d4-new-log", START + 7200, 1, mode="append")
    result = archive_and_commit(manifest, archive_dir)
    second_commit = run("rev-parse", "HEAD")
    assert second_commit != first_commit
    (target,) = archive_dir.rglob("*-a1b2c3d4.csv")
    assert str(target) in result and second_commit[:8] in result
    started = datetime.fromtimestamp(START + 7200)
    assert run("log", "-1", "--format=%s") == f"VRM session {started:%Y-%m-%d %H:%M} a1b2c3d4: operator_stopped, 1 rows"
    assert target.relative_to(tmp_path).as_posix() in run("ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert run("diff", "--cached", "--name-only") == "unrelated.txt"
    assert "already committed" in archive_and_commit(manifest, archive_dir)


@pytest.fixture
def vrm_window(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from vrm_logger import app

    def unexpected_serial_client():
        pytest.fail("The VRM window must use a simulated client in these tests")

    monkeypatch.setattr(app, "SquidSerialClient", unexpected_serial_client)
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = app.MainWindow(force_simulated=True)
    yield window
    window.close()
    application.processEvents()


def test_save_from_widgets_preserves_archive_dir(tmp_path, monkeypatch, vrm_window):
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    archive_dir = str(tmp_path / "archive")
    vrm_window._config = config.AppConfig(archive_dir=archive_dir)
    vrm_window.interval_spin.setValue(5)

    vrm_window._save_from_widgets()

    saved = config.load_config()
    assert saved.archive_dir == archive_dir
    assert saved.interval_s == 5


@pytest.mark.parametrize("stop_before_close", [False, True])
def test_live_finalization_archives_off_thread_and_close_waits(tmp_path, monkeypatch, vrm_window, stop_before_close):
    from vrm_logger import app

    source = tmp_path / "run.csv"
    write_rows(source, START, [(1, 1)])
    archive_dir = tmp_path / "archive"
    vrm_window._config.archive_dir = str(archive_dir)
    # Exercise the live finalization branch without hardware or home config.
    vrm_window._simulated = False
    vrm_window._client = None
    vrm_window._csv_handle = source.open("a", encoding="utf-8")
    vrm_window._session_start_epoch = START
    vrm_window._session_record = {
        "output_path": source, "session_id": "live-session", "outcome": "operator_stopped",
        "row_count": 1, "write_mode": "new", "interval_s": 1, "spacing_mode": "Linear",
        "display_unit": "Volts", "baseline_volts": (1, 2, 3), "calibration": {},
        "handoff_context": {}, "device_port": "COM3", "error": "",
    }
    worker_ids = []

    def record_thread(manifest, directory):
        worker_ids.append(threading.get_ident())
        return archive_and_commit(manifest, directory)

    monkeypatch.setattr(app, "archive_and_commit", record_thread)
    if stop_before_close:
        vrm_window._worker_finished()
    vrm_window.close()

    assert len(worker_ids) == 1 and worker_ids[0] != threading.get_ident()
    (target,) = archive_dir.rglob("*.csv")
    console = vrm_window.console_output.toPlainText()
    assert str(target) in console and "not a git repo" in console


def test_load_existing_config_and_roundtrip_archive_dir(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"port": "COM7", "interval_s": 5}), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_FILE", path)

    loaded = config.load_config()
    assert loaded.archive_dir == ""
    assert (loaded.port, loaded.interval_s) == ("COM7", 5)
    loaded.archive_dir = str(tmp_path / "archive")
    config.save_config(loaded)
    assert config.load_config() == loaded
