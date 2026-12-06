"""Configuration, locking and SQLite for session migration."""

import os
import re
import sqlite3
import stat
import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

if sys.version_info < (3, 11):
    sys.exit("Codex session migration requires Python 3.11 or newer.")

import tomllib


PROJECT = Path(__file__).resolve().parent
DEFAULT_CONFIG = PROJECT / "config.toml"
SNAPSHOT_NAME = re.compile(r"codex-(?:hf|git)-[0-9]{8}-[0-9]{6}")
COMMIT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
HF_DATASET_ID = re.compile(r"[\w.-]+/[\w.-]+", re.ASCII)
LOG_DIRECTORIES = ("sessions", "archived_sessions")
DATABASES = ("state_5.sqlite", "thread_history_1.sqlite", "sqlite/codex.db")
SESSION_FILES = ("session_index.jsonl", *DATABASES)


@dataclass(frozen=True)
class Config:
    formal: Path
    test: Path
    backups: Path
    checkout: Path
    dataset_id: str
    branch: str
    keep: int
    utc_offset_minutes: int
    desktop_command: tuple[str, ...] = ()
    process_names: tuple[str, ...] = ()

    @property
    def dedicated_copy(self):
        return self.test == self.test.parent.parent / ".codex_copy" / ".codex"

    @property
    def test_runtime(self):
        return self.test.with_name(self.test.name + "-runtime")

    @property
    def test_lock(self):
        # Keep the lock outside a removable copy root, including between migrations.
        return self.test.parent if self.dedicated_copy else self.test

    @property
    def history_view(self):
        return self.formal.with_name(self.formal.name + "-history-view")

    def scratch_prefix(self, operation):
        return f".{operation}-" if self.dedicated_copy else f"{self.test.name}.{operation}-"

    def timestamp(self):
        zone = timezone(timedelta(minutes=self.utc_offset_minutes))
        return datetime.now(zone).strftime("%Y%m%d-%H%M%S")

    @property
    def dataset_url(self):
        return f"https://huggingface.co/datasets/{self.dataset_id}"


def load_config(file):
    file = file.resolve()
    if not file.is_file():
        raise ValueError(f"Missing configuration: {file}. See {PROJECT / 'config.example.toml'}.")
    with file.open("rb") as source:
        data = tomllib.load(source)
    paths = data.get("paths", {})
    repo = data.get("repository", {})
    desktop = data.get("desktop", {})
    if not all(isinstance(section, dict) for section in (paths, repo, desktop)):
        raise ValueError("Use TOML tables for paths, repository and desktop.")

    def path(key, default):
        value = paths.get(key, str(default))
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"paths.{key} must be a nonempty path.")
        candidate = file.parent / Path(os.path.expandvars(value)).expanduser()
        try:
            if is_redirected(candidate.lstat()):
                raise ValueError(f"Use a physical directory for paths.{key}: {candidate}")
        except FileNotFoundError:
            pass
        return candidate.resolve()

    formal = path("formal_home", Path.home() / ".codex")
    test = path("test_home", formal.parent / ".codex_copy" / ".codex")
    backups = path("backup_root", formal.parent / ".codex-backups")
    checkout = path("checkout", Path.home() / ".codex-session-backup-cache")
    test_runtime = test.with_name(test.name + "-runtime")
    history_view = formal.with_name(formal.name + "-history-view")
    directories = (formal, test, test_runtime, history_view, backups, checkout)
    for index, left in enumerate(directories):
        if left == left.parent or file.is_relative_to(left) or PROJECT.is_relative_to(left):
            raise ValueError(f"Use a dedicated data directory: {left}")
        for right in directories[index + 1:]:
            if left.is_relative_to(right) or right.is_relative_to(left):
                raise ValueError(f"Data directories must be separate: {left} and {right}")

    dataset_id = repo.get("dataset_id")
    if repo.get("url") is not None:
        raise ValueError("Replace repository.url with repository.dataset_id to use Hugging Face storage.")
    if (not isinstance(dataset_id, str) or not HF_DATASET_ID.fullmatch(dataset_id)
            or any(part in (".", "..") for part in dataset_id.split("/"))):
        raise ValueError("Set repository.dataset_id to OWNER/PRIVATE-DATASET.")
    branch = repo.get("branch", "main")
    keep = repo.get("keep", 5)
    offset = repo.get("timestamp_utc_offset_minutes", 0)
    if not isinstance(branch, str) or not branch or branch.startswith("-") or branch == "HEAD":
        raise ValueError("Set repository.branch to a dataset branch name.")
    if type(keep) is not int or keep < 1:
        raise ValueError("repository.keep must be a positive integer.")
    if type(offset) is not int or not -1439 <= offset <= 1439:
        raise ValueError("repository.timestamp_utc_offset_minutes must be between -1439 and 1439.")
    command = desktop.get("command", [])
    names = desktop.get("process_names", [])
    for key, value in (("command", command), ("process_names", names)):
        if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
            raise ValueError(f"desktop.{key} must be an array of nonempty strings.")
    return Config(formal, test, backups, checkout, dataset_id, branch, keep, offset,
                  tuple(command), tuple(names))


def snapshot_member(name, raw_path):
    relative = PurePosixPath(raw_path)
    if (len(relative.parts) < 2 or relative.parts[0] != name or ".." in relative.parts
            or any("\\" in part or ":" in part for part in relative.parts)):
        raise ValueError(f"Invalid snapshot path: {raw_path}")
    remainder = relative.parts[1:]
    if remainder[0] not in (*LOG_DIRECTORIES, "sqlite", *SESSION_FILES):
        return None
    if os.name == "nt" and any(PureWindowsPath(part).is_reserved() or part.endswith((".", " "))
                              for part in relative.parts):
        raise ValueError(f"Snapshot path is incompatible with Windows: {relative}")
    if ("/".join(remainder) not in SESSION_FILES
            and not (remainder[0] in LOG_DIRECTORIES and len(remainder) > 1)):
        raise ValueError(f"Unexpected snapshot entry: {relative}")
    return relative


def is_redirected(metadata):
    return (stat.S_ISLNK(metadata.st_mode)
            or getattr(metadata, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1))


@contextmanager
def directory_lock(directory):
    directory.parent.mkdir(parents=True, exist_ok=True)
    lock = directory.parent / f"{directory.name}.codex-migration.lock"
    with lock.open("a+b", buffering=0) as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError(f"Could not lock {directory}: {error}") from error
        yield



def connect(path, mode="ro"):
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"Missing or redirected database: {path}")
    return closing(sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True))


def check_database(db, path):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError(f"SQLite integrity check failed: {path}")


def backup_database(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with connect(source) as live, closing(sqlite3.connect(target)) as snapshot:
        live.backup(snapshot)
        snapshot.execute("PRAGMA journal_mode=DELETE").fetchone()
        check_database(snapshot, target)


def rollout_relative(value, home):
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        return None
    prefix = "\\\\?\\"
    if os.name == "nt" and path.drive.startswith(prefix) and not home.drive.startswith(prefix):
        # Codex can store an extended-length spelling of the same Windows path.
        home_name = str(home)
        if home_name.startswith("\\\\"):
            home_name = "UNC\\" + home_name[2:]
        home = Path(prefix + home_name)
    if not path.is_relative_to(home):
        return None
    relative = path.relative_to(home)
    if len(relative.parts) < 2 or relative.parts[0] not in LOG_DIRECTORIES:
        return None
    return relative
