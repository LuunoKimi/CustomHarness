"""Fetch the latest CustomHarness release from GitHub and update the install."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import tarfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import urlparse

from . import __version__

DEFAULT_REPO_URL = "https://github.com/LuunoKimi/CustomHarness"
DEFAULT_BRANCH = "main"

_VERSION_RE = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.M)


class UpdateError(RuntimeError):
    """Raised when checking or applying an update fails."""


@dataclass
class UpdateResult:
    changed: bool
    old_version: str
    new_version: str
    target: Path
    source: str
    backup: Path | None = None
    updated: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    note: str = ""


def repo_url() -> str:
    return (
        os.environ.get("CUSTOMHARNESS_REPO_URL")
        or os.environ.get("AGENT_RUN_REPO_URL")
        or DEFAULT_REPO_URL
    ).strip()


def branch_name() -> str:
    return (
        os.environ.get("CUSTOMHARNESS_BRANCH") or DEFAULT_BRANCH
    ).strip() or DEFAULT_BRANCH


def archive_url(url: str | None = None, branch: str | None = None) -> str:
    raw = (url or repo_url()).strip().rstrip("/")
    if raw.endswith(".git"):
        raw = raw[:-4]
    parsed = urlparse(raw)
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.scheme in ("http", "https") and parsed.netloc.lower() == "github.com":
        if len(parts) < 2:
            raise UpdateError(f"invalid GitHub repository URL: {raw}")
        owner, repo = parts[0], parts[1]
    elif raw.startswith("git@github.com:"):
        tail = raw.split(":", 1)[1].rstrip("/")
        bits = tail.split("/")
        if len(bits) < 2:
            raise UpdateError(f"invalid GitHub repository URL: {raw}")
        owner, repo = bits[0], bits[1]
    else:
        raise UpdateError(
            f"unsupported repository URL {raw!r} — expected https://github.com/<owner>/<repo>"
        )
    ref = (branch or branch_name()).strip() or DEFAULT_BRANCH
    return f"https://codeload.github.com/{owner}/{repo}/tar.gz/refs/heads/{ref}"


def _download(url: str, timeout: float = 30.0) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"CustomHarness/{__version__}",
            "Accept": "application/gzip, application/octet-stream",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise UpdateError(
            f"GitHub returned HTTP {exc.code} for {url} — check the repository and branch"
        ) from exc
    except urllib.error.URLError as exc:
        raise UpdateError(f"could not reach GitHub: {exc.reason}") from exc
    except OSError as exc:
        raise UpdateError(f"download failed: {exc}") from exc


def _extract_resources(data: bytes) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                parts = PurePosixPath(member.name).parts
                if "resources" not in parts:
                    continue
                index = parts.index("resources")
                rel_parts = parts[index + 1 :]
                if not rel_parts or ".." in rel_parts or "__pycache__" in rel_parts:
                    continue
                rel = "/".join(rel_parts)
                if rel.endswith(".pyc"):
                    continue
                if (
                    rel != "agent-run.py"
                    and not rel.startswith("agent_run/")
                    and not re.fullmatch(r"skills/[^/]+/SKILL\.md", rel)
                ):
                    continue
                handle = archive.extractfile(member)
                if handle is None:
                    continue
                files[rel] = handle.read()
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise UpdateError(f"downloaded update archive is invalid: {exc}") from exc
    if "agent-run.py" not in files or "agent_run/__init__.py" not in files:
        raise UpdateError(
            "downloaded archive does not contain CustomHarness resources "
            "(expected resources/agent-run.py and resources/agent_run/)"
        )
    return files


def _version_from_text(text: str, fallback: str = "") -> str:
    match = _VERSION_RE.search(text)
    return match.group(1) if match else fallback


def _read_version(target: Path) -> str:
    init_file = target / "agent_run" / "__init__.py"
    try:
        return _version_from_text(init_file.read_text(encoding="utf-8"), __version__)
    except OSError:
        return __version__


def default_target() -> Path:
    """Return the running source/install directory that contains agent-run.py."""
    return Path(__file__).resolve().parent.parent


def _is_source_checkout(target: Path) -> bool:
    return target.name == "resources" and (
        (target.parent / ".git").exists() or (target.parent / "install.sh").exists()
    )


def _label(path: Path, target: Path) -> str:
    try:
        return path.relative_to(target).as_posix()
    except ValueError:
        try:
            return path.relative_to(Path.home()).as_posix()
        except ValueError:
            return str(path)


def _backup_target(
    target: Path,
    skill_paths: list[Path],
    backup_root: str | Path | None = None,
) -> Path:
    base = (
        Path(backup_root).expanduser()
        if backup_root
        else Path.home() / ".customharness" / "backups" / "updates"
    )
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = base / stamp
    suffix = 1
    while dest.exists():
        dest = base / f"{stamp}-{suffix}"
        suffix += 1
    dest.mkdir(parents=True, exist_ok=False)
    app_backup = dest / "app"
    launcher = target / "agent-run.py"
    if launcher.is_file():
        app_backup.mkdir(parents=True, exist_ok=True)
        shutil.copy2(launcher, app_backup / "agent-run.py")
    package = target / "agent_run"
    if package.is_dir():
        app_backup.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            package,
            app_backup / "agent_run",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    skills_dir = target / "skills"
    if skills_dir.is_dir():
        app_backup.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            skills_dir,
            app_backup / "skills",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    for path in skill_paths:
        if not path.is_file():
            continue
        try:
            rel = Path(*path.parts[-2:])
        except (IndexError, ValueError):
            rel = Path(path.name)
        skill_backup = dest / "skills" / rel
        skill_backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, skill_backup)
    return dest


@dataclass
class UpdatePlan:
    """Prepared update: downloaded bytes and the diff against the target."""

    app_dir: Path
    old_version: str
    new_version: str
    source: str
    targets: dict[Path, bytes]
    updated: list[Path]
    added: list[Path]
    removed: list[Path]
    external_skill_paths: list[Path]

    @property
    def changed(self) -> bool:
        return bool(self.updated or self.added or self.removed)

    def result(self, *, backup: Path | None = None, note: str = "") -> UpdateResult:
        return UpdateResult(
            changed=self.changed,
            old_version=self.old_version,
            new_version=self.new_version,
            target=self.app_dir,
            source=self.source,
            backup=backup,
            updated=[_label(path, self.app_dir) for path in self.updated],
            added=[_label(path, self.app_dir) for path in self.added],
            removed=[_label(path, self.app_dir) for path in self.removed],
            note=note,
        )


def prepare_update(
    target: str | Path | None = None,
    *,
    fetch: Callable[[str], bytes] | None = None,
    repo: str | None = None,
    branch: str | None = None,
) -> UpdatePlan:
    """Download the latest branch and compute the file changes without writing."""
    app_dir = Path(target).expanduser().resolve() if target else default_target()
    if not (app_dir / "agent_run").is_dir():
        raise UpdateError(
            f"cannot find an installed agent_run package under {app_dir} "
            "(run this from the installed command)"
        )

    url = archive_url(repo, branch)
    fetch_fn = fetch or _download
    try:
        payload = fetch_fn(url)
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError(f"could not fetch {url}: {exc}") from exc

    files = _extract_resources(payload)
    old_version = _read_version(app_dir)
    new_version = _version_from_text(
        files["agent_run/__init__.py"].decode("utf-8", "replace"), old_version
    )

    runtime_files = {
        rel: data
        for rel, data in files.items()
        if rel == "agent-run.py" or rel.startswith("agent_run/")
    }
    skill_files = {
        rel: data for rel, data in files.items() if rel.startswith("skills/")
    }

    targets: dict[Path, bytes] = {
        app_dir / rel: data for rel, data in runtime_files.items()
    }
    external_skill_paths: list[Path] = []
    if skill_files:
        if _is_source_checkout(app_dir):
            for rel, data in skill_files.items():
                targets[app_dir / rel] = data
        else:
            skill_base = Path.home() / ".config" / "agent-run" / "skills"
            for rel, data in skill_files.items():
                rel_skill = PurePosixPath(rel).relative_to("skills")
                skill_path = skill_base / Path(*rel_skill.parts)
                targets[skill_path] = data
                external_skill_paths.append(skill_path)

    updated: list[Path] = []
    added: list[Path] = []
    for path, data in sorted(targets.items(), key=lambda item: str(item[0])):
        if path.is_file():
            try:
                if path.read_bytes() != data:
                    updated.append(path)
            except OSError as exc:
                raise UpdateError(f"cannot read {path}: {exc}") from exc
        else:
            added.append(path)

    removed: list[Path] = []
    package_dir = app_dir / "agent_run"
    expected_runtime = {
        path for path in targets if app_dir in path.parents
    }
    if package_dir.is_dir():
        for existing in sorted(package_dir.rglob("*.py")):
            if existing not in expected_runtime and existing.is_file():
                removed.append(existing)

    return UpdatePlan(
        app_dir=app_dir,
        old_version=old_version,
        new_version=new_version,
        source=url,
        targets=targets,
        updated=updated,
        added=added,
        removed=removed,
        external_skill_paths=external_skill_paths,
    )


def apply_update(
    plan: UpdatePlan,
    *,
    backup_root: str | Path | None = None,
) -> UpdateResult:
    """Write a prepared update to disk and return the completed result."""
    if not plan.changed:
        return plan.result()

    backup: Path | None = None
    note = ""
    try:
        backup = _backup_target(
            plan.app_dir,
            [path for path in plan.external_skill_paths if path.exists()],
            backup_root,
        )
    except OSError as exc:
        note = f"backup could not be created: {exc}"

    for path in plan.updated + plan.added:
        data = plan.targets[path]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.update-{os.getpid()}")
            tmp.write_bytes(data)
            try:
                os.chmod(tmp, 0o755 if path.name == "agent-run.py" else 0o644)
            except OSError:
                pass
            os.replace(tmp, path)
        except OSError as exc:
            raise UpdateError(f"could not write {path}: {exc}") from exc

    for path in plan.removed:
        try:
            path.unlink()
        except OSError as exc:
            raise UpdateError(f"could not remove stale file {path}: {exc}") from exc

    package_dir = plan.app_dir / "agent_run"
    for cache in package_dir.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)

    return plan.result(backup=backup, note=note)


def check_update(
    target: str | Path | None = None,
    *,
    fetch: Callable[[str], bytes] | None = None,
    repo: str | None = None,
    branch: str | None = None,
) -> UpdatePlan:
    """Check whether an update exists, returning the prepared plan."""
    return prepare_update(target=target, fetch=fetch, repo=repo, branch=branch)


def perform_update(
    target: str | Path | None = None,
    *,
    fetch: Callable[[str], bytes] | None = None,
    backup_root: str | Path | None = None,
    repo: str | None = None,
    branch: str | None = None,
) -> UpdateResult:
    """Download the latest GitHub branch and sync runtime files into ``target``."""
    plan = prepare_update(target=target, fetch=fetch, repo=repo, branch=branch)
    return apply_update(plan, backup_root=backup_root)


# --------------------------------------------------------------------------- #
# Pending "What's new" notice shown once after an update restart
# --------------------------------------------------------------------------- #

def notice_path() -> Path:
    override = (
        os.environ.get("CUSTOMHARNESS_UPDATE_NOTICE")
        or os.environ.get("AGENT_RUN_UPDATE_NOTICE")
        or ""
    ).strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "agent-run" / "update_notice.json"


def write_update_notice(result: UpdateResult) -> Path | None:
    """Persist the details of a successful update for the next launch."""
    if not result.changed:
        return None
    payload = {
        "version": result.new_version,
        "old_version": result.old_version,
        "updated": list(result.updated),
        "added": list(result.added),
        "removed": list(result.removed),
        "backup": str(result.backup) if result.backup is not None else "",
        "source": result.source,
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    path = notice_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)
        return path
    except OSError:
        return None


def load_update_notice() -> dict[str, object] | None:
    path = notice_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    version = str(data.get("version") or "").strip()
    if not version:
        return None
    return data


def clear_update_notice() -> None:
    try:
        notice_path().unlink()
    except OSError:
        pass
