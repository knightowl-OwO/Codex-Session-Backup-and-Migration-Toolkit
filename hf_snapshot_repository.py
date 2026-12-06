"""Store and retrieve session snapshots in a private Hugging Face dataset."""

import hashlib
import os
import shutil
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory

from codex_session_common import COMMIT_ID, SESSION_FILES, SNAPSHOT_NAME, is_redirected, snapshot_member


ENDPOINT = "https://huggingface.co"


def snapshot_order(name):
    return name.split("-", 2)[2], name


def filesystem_path(path):
    """Use the same Windows path syntax for downloads, validation and cleanup."""
    if os.name != "nt":
        return path
    text = str(path.absolute())
    if text.startswith("\\\\?\\"):
        return path
    if text.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + text[2:])
    return Path("\\\\?\\" + text)


@contextmanager
def download_staging(checkout):
    scratch = TemporaryDirectory(prefix=".download-", dir=filesystem_path(checkout))
    try:
        yield Path(scratch.name)
    except BaseException as failure:
        try:
            scratch.cleanup()
        except OSError as error:
            failure.add_note(f"Could not clean download staging {scratch.name}: {error}")
        raise
    else:
        scratch.cleanup()


class HuggingFaceRepository:
    def __init__(self, config):
        self.config = config
        self.path = config.checkout
        self.repo_id = config.dataset_id

    @cached_property
    def api(self):
        try:
            from huggingface_hub import HfApi
        except ImportError as error:
            raise RuntimeError("Install huggingface_hub with this Python before using a Hugging Face dataset.") from error
        return HfApi(endpoint=ENDPOINT, token=True)

    def head(self):
        info = self.api.dataset_info(self.repo_id, revision=self.config.branch, timeout=30)
        if info.private is not True:
            raise ValueError(f"Use a private Hugging Face dataset for session backups: {self.repo_id}")
        if not COMMIT_ID.fullmatch(info.sha or ""):
            raise ValueError(f"Missing dataset revision for {self.repo_id}:{self.config.branch}")
        return info.sha

    def names(self, revision):
        names = (
            entry.path for entry in self.api.list_repo_tree(self.repo_id, revision=revision, repo_type="dataset")
            if SNAPSHOT_NAME.fullmatch(entry.path) and not hasattr(entry, "blob_id")
        )
        return sorted(names, key=snapshot_order)

    def select(self, name):
        if name is not None and not SNAPSHOT_NAME.fullmatch(name):
            raise ValueError("Specify codex-hf-YYYYMMDD-HHMMSS or an existing codex-git snapshot name.")
        head = self.head()
        choices = self.names(head)
        if name is None:
            if not choices:
                raise ValueError(f"No snapshot directories on {self.config.branch}.")
            return head, choices[-1]
        if name in choices:
            return head, name
        from huggingface_hub.errors import RemoteEntryNotFoundError

        for commit in self.api.list_repo_commits(self.repo_id, revision=head, repo_type="dataset"):
            if commit.commit_id == head:
                continue
            try:
                entries = self.api.get_paths_info(
                    self.repo_id, name, revision=commit.commit_id, repo_type="dataset",
                )
            except RemoteEntryNotFoundError:
                continue
            if any(entry.path == name and not hasattr(entry, "blob_id") for entry in entries):
                return commit.commit_id, name
        raise ValueError(f"Snapshot not found in {self.config.branch}: {name}")

    def check_cache_location(self):
        if self.path.is_symlink() or (self.path.exists() and not self.path.is_dir()):
            raise ValueError(f"Use a physical directory for paths.checkout: {self.path}")

    def pinned_snapshot(self, revision, name):
        if not COMMIT_ID.fullmatch(revision) or not SNAPSHOT_NAME.fullmatch(name):
            raise ValueError("Invalid pinned Hugging Face snapshot")
        self.check_cache_location()
        cache = self.path / ".pinned"
        key = hashlib.sha256(f"{self.repo_id}\n{revision}\n{name}".encode("utf-8")).hexdigest()
        pinned = cache / key
        if pinned.resolve() != pinned:
            raise ValueError(f"Redirected snapshot cache path: {pinned}")
        if pinned.exists():
            return pinned
        # Existing receipts refer to the snapshot identity rather than a cache path.
        legacy = cache / self.repo_id / revision / name
        if legacy.resolve() != legacy:
            raise ValueError(f"Redirected snapshot cache path: {legacy}")
        if legacy.is_dir():
            return legacy
        return pinned

    def extract(self, revision, name, staging):
        pinned = self.pinned_snapshot(revision, name)
        if not pinned.is_dir():
            self.download(revision, name, pinned)
        target = staging / name
        shutil.copytree(filesystem_path(pinned), filesystem_path(target), symlinks=True)
        return target

    def download(self, revision, name, pinned):
        from huggingface_hub import snapshot_download
        from huggingface_hub.errors import LocalEntryNotFoundError

        files = {}
        for entry in self.api.list_repo_tree(
            self.repo_id, path_in_repo=name, recursive=True, revision=revision, repo_type="dataset",
        ):
            if not hasattr(entry, "blob_id"):
                continue
            if snapshot_member(name, entry.path) is not None:
                files[entry.path] = entry
        if any(f"{name}/{path}" not in files for path in SESSION_FILES):
            raise ValueError(f"Snapshot {name} is missing required session files.")
        filesystem_path(pinned.parent).mkdir(parents=True, exist_ok=True)
        with download_staging(self.path) as root:
            try:
                snapshot_download(
                    self.repo_id, repo_type="dataset", revision=revision, local_dir=root,
                    allow_patterns=f"{name}/**", endpoint=ENDPOINT, token=True,
                )
            except LocalEntryNotFoundError as error:
                cause = error.__cause__
                if cause is not None:
                    detail = type(cause).__name__
                    status = getattr(getattr(cause, "response", None), "status_code", None)
                    if status is not None:
                        detail += f", HTTP {status}"
                    error.add_note(f"Hugging Face download of {name} failed ({detail}).")
                raise
            downloaded = root / name
            for path in downloaded.rglob("*"):
                if path.is_file() and path.relative_to(root).as_posix() not in files:
                    path.unlink()
            for path, entry in files.items():
                validate_file(root / path, entry)
            downloaded.rename(filesystem_path(pinned))

    def publish(self, snapshot, *, parent=None, retain_inputs=False):
        head = self.head() if parent is None else parent
        latest = self.path / "latest"
        if (latest.resolve() != latest or
                (latest.exists() and (not latest.is_dir() or any(
                    not entry.is_dir() or is_redirected(entry.lstat()) or not SNAPSHOT_NAME.fullmatch(entry.name)
                    for entry in latest.iterdir()
                )))):
            raise ValueError(f"Expected a dedicated latest-snapshot directory: {latest}")
        from huggingface_hub import CommitOperationAdd, CommitOperationDelete

        name = snapshot.name
        existing = self.names(head)
        if name in existing:
            raise RuntimeError(f"Snapshot already exists: {name}")
        ranked = sorted([*existing, name], key=snapshot_order)
        if name != ranked[-1] and retain_inputs:
            raise ValueError("The merged snapshot timestamp is older than an input. Check the clock and UTC offset.")
        expired = [] if retain_inputs else ranked[:-self.config.keep]
        if name in expired:
            raise ValueError("The snapshot timestamp precedes the retained backups. Check the clock and UTC offset.")
        operations = [
            CommitOperationAdd(path_in_repo=f"{name}/{path.relative_to(snapshot).as_posix()}", path_or_fileobj=path)
            for path in sorted(snapshot.rglob("*")) if path.is_file()
        ]
        operations.extend(CommitOperationDelete(path, is_folder=True) for path in expired)
        self.api.create_commit(
            self.repo_id, operations=operations, repo_type="dataset", revision=self.config.branch,
            parent_commit=head,
            commit_message=f"{'Merge' if retain_inputs else 'Back up'} Codex sessions {name}",
        )
        try:
            return self.show_snapshot(snapshot)
        except (OSError, ValueError) as error:
            raise RuntimeError(f"Uploaded {name}, but could not refresh its local copy at {self.path}.") from error

    def show_snapshot(self, snapshot):
        latest = self.path / "latest"
        previous = snapshot.parent / "previous"
        candidate = snapshot.parent / "latest"
        candidate.mkdir()
        name = snapshot.name
        snapshot.rename(candidate / name)
        had_previous = latest.exists()
        if had_previous:
            latest.rename(previous)
        try:
            candidate.rename(latest)
        except OSError:
            if had_previous:
                previous.rename(latest)
            raise
        return latest / name


def validate_file(path, entry):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != entry.size:
        raise ValueError(f"Missing or incomplete downloaded file: {entry.path}")
    with path.open("rb") as source:
        if entry.lfs:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            expected = entry.lfs.sha256
        else:
            blob = hashlib.sha1(f"blob {entry.size}\0".encode("ascii"), usedforsecurity=False)
            digest = hashlib.file_digest(source, lambda: blob).hexdigest()
            expected = entry.blob_id
    if digest != expected:
        raise ValueError(f"Downloaded file failed integrity validation: {entry.path}")
