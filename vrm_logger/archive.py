"""Preserve completed VRM session snapshots and optionally commit them locally."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from rapidpy_common.paths import absolute_io_path

from .history import VrmSessionSummary, _hash_prefix, _read_manifest, session_from_manifest
from .session_manifest import file_sha256, vrm_manifest_path


_SHORT_ID_LENGTH = 8
_ARCHIVE_NAME = re.compile(r"vrm-\d{8}-\d{4}-[A-Za-z0-9._-]{1,8}\.csv")


def _check_archive_csv(path: Path, size: int, digest: str) -> None:
    if path.is_symlink() or not path.is_file() or path.stat().st_size != size or file_sha256(path) != digest:
        raise FileExistsError(f"Different archive CSV already exists at {path}")


def _check_archive_manifest(path: Path, manifest: bytes) -> None:
    if path.is_symlink() or not path.is_file() or path.read_bytes() != manifest:
        raise FileExistsError(f"Different archive manifest already exists at {path}")


def _publish(source: Path, destination: Path) -> None:
    # Windows rename fails if the destination exists. POSIX rename replaces it.
    if os.name == "nt":
        source.rename(destination)
    else:
        os.link(source, destination)


def archive_session(summary: VrmSessionSummary, archive_dir: Path) -> Path:
    """Archive the verified CSV bytes at session close and the selected sidecar."""
    if summary.manifest_path is None:
        raise ValueError("Cannot archive an open/interrupted session without a manifest")
    source = summary.csv_path
    if source is None or summary.manifest is None or summary.status == "unreadable":
        raise ValueError(summary.reason or "Cannot archive an unreadable session")
    if summary.session_start_utc is None:
        raise ValueError("Cannot archive a session without a start time")

    # Use the recorded UTC timestamp so another workstation produces the same path.
    start = summary.session_start_utc
    short_id = summary.session_id[:_SHORT_ID_LENGTH]
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,8}", short_id):
        raise ValueError("Invalid archive session ID")
    target = Path(archive_dir) / f"{start:%Y}" / f"{start:%m}" / f"vrm-{start:%Y%m%d-%H%M}-{short_id}.csv"
    arch_csv = absolute_io_path(target)
    arch_manifest = vrm_manifest_path(arch_csv)
    size = summary.manifest.get("output_size_bytes", 0)
    digest = summary.manifest.get("output_sha256", "").lower()
    if size <= 0 or not digest:
        raise ValueError("Cannot archive a session without a recorded CSV size and checksum")
    manifest_bytes = absolute_io_path(summary.manifest_path).read_bytes()
    csv_exists = arch_csv.exists() or arch_csv.is_symlink()
    manifest_exists = arch_manifest.exists() or arch_manifest.is_symlink()
    if csv_exists:
        _check_archive_csv(arch_csv, size, digest)
    if manifest_exists:
        _check_archive_manifest(arch_manifest, manifest_bytes)
    if csv_exists and manifest_exists:
        return target

    arch_csv.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".vrm-", dir=arch_csv.parent) as staging:
        stage_manifest = Path(staging) / arch_manifest.name
        stage_manifest.write_bytes(manifest_bytes)
        if _read_manifest(stage_manifest).manifest != summary.manifest:
            raise ValueError("Session manifest changed after scanning")

        if not csv_exists:
            stage_csv = Path(staging) / arch_csv.name
            with stage_csv.open("wb") as handle:
                _hash_prefix(source, size, copy_to=handle)
            if stage_csv.stat().st_size != size or file_sha256(stage_csv) != digest:
                raise ValueError("CSV checksum does not match the session manifest")
            # Publish complete files without replacing existing names. If another
            # writer won the race, accept only its matching snapshot and sidecar.
            try:
                _publish(stage_csv, arch_csv)
            except FileExistsError:
                _check_archive_csv(arch_csv, size, digest)
        if not manifest_exists:
            try:
                _publish(stage_manifest, arch_manifest)
            except FileExistsError:
                _check_archive_manifest(arch_manifest, manifest_bytes)
    return target


def _find_git() -> str | None:
    git = shutil.which("git")
    if git:
        return git
    local = os.environ.get("LOCALAPPDATA")
    if local:
        desktop = Path(local) / "GitHubDesktop"
        candidates = list(desktop.glob("app-*/resources/app/git/cmd/git.exe"))
        if candidates:
            return str(max(candidates, key=lambda path: path.stat().st_mtime))
    return None


def _inside_git_work_tree(git: str, directory: Path) -> bool:
    result = subprocess.run([git, "rev-parse", "--is-inside-work-tree"], cwd=directory, capture_output=True)
    if result.returncode and b"not a git repository" not in result.stderr:
        result.check_returncode()
    return result.stdout.strip() == b"true"


def commit_archive(archive_dir: Path, message: str) -> str | None:
    """Commit changed archive pairs, leaving unrelated staged changes staged."""
    archive_dir = Path(archive_dir).resolve()
    if not archive_dir.is_dir():
        return None
    git = _find_git()
    if git is None:
        if any((directory / ".git").exists() for directory in (archive_dir, *archive_dir.parents)):
            raise FileNotFoundError("Git was not found on PATH or in GitHub Desktop")
        return None

    if not _inside_git_work_tree(git, archive_dir):
        return None

    def run(*args: str, input: bytes | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [git, "-c", "core.autocrlf=false", "--literal-pathspecs", *args],
            cwd=archive_dir, input=input,
            capture_output=True, check=True,
        )

    paths = set()
    for path in archive_dir.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/vrm-*.csv"):
        sidecar = vrm_manifest_path(path)
        if (not _ARCHIVE_NAME.fullmatch(path.name) or path.is_symlink() or sidecar.is_symlink()
                or not path.is_file() or not sidecar.is_file()
                or path.parent.is_symlink() or path.parent.parent.is_symlink()):
            continue
        paths.update(item.relative_to(archive_dir).as_posix().encode("utf-8") for item in (path, sidecar))
    if not paths:
        return None
    pathspec = ("--pathspec-from-file=-", "--pathspec-file-nul")
    path_input = b"\0".join(sorted(paths)) + b"\0"
    run("add", *pathspec, input=path_input)
    staged = run("diff", "--cached", "--name-only", "--relative", "-z").stdout.split(b"\0")
    if paths.isdisjoint(staged):
        return None
    run("commit", "--only", "-m", message, *pathspec, input=path_input)
    return run("rev-parse", "HEAD").stdout.decode("ascii").strip()


def archive_and_commit(manifest_path: Path, archive_dir: str | Path) -> str:
    """Archive an eligible session and return a console message for every outcome."""
    archived = None
    try:
        if isinstance(archive_dir, str):
            archive_dir = archive_dir.strip()
            if not archive_dir:
                return "VRM auto-archive skipped (archive directory is empty)"

        summary = session_from_manifest(manifest_path)
        if summary.manifest is None:
            raise ValueError(summary.reason)
        provenance = summary.manifest.get("provenance", {}).get("kind")
        if provenance != "live_hardware":
            return f"VRM auto-archive skipped ({provenance or 'unknown'} provenance)"
        if not summary.row_count:
            return "VRM auto-archive skipped (zero rows)"
        if summary.session_start_utc is None:
            raise ValueError("Session start time is missing")

        directory = Path(archive_dir)
        archived = archive_session(summary, directory)
        started = summary.session_start_utc.astimezone()
        message = (
            f"VRM session {started:%Y-%m-%d %H:%M} {summary.session_id[:_SHORT_ID_LENGTH]}: "
            f"{summary.outcome}, {summary.row_count} rows"
        )
        commit = commit_archive(directory, message)
        if commit:
            return f"Archived VRM session to {archived} (commit {commit[:8]})"
        git = _find_git()
        status = "already committed" if git and _inside_git_work_tree(git, directory) else "not a git repo"
        return f"Archived VRM session to {archived} ({status})"
    except Exception as exc:
        stderr = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else None
        detail = stderr.decode(errors="replace").strip() if stderr else str(exc)
        if archived is not None:
            return f"Archived VRM session to {archived}, but the Git commit failed: {detail}"
        return f"VRM auto-archive failed for {manifest_path}: {detail}"
