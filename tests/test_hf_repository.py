"""Exercise snapshot selection, retention and large-file publishing for HF."""

import hashlib
import os
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backup_codex_sessions import backup
from huggingface_hub.errors import LocalEntryNotFoundError, RemoteEntryNotFoundError
from codex_session_common import Config, SESSION_FILES
from hf_snapshot_repository import HuggingFaceRepository, download_staging, filesystem_path
from restore_snapshot import pin, provenance

HEAD = "a" * 40
PARENT = "b" * 40
INTERMEDIATE = "c" * 40
FIRST = "codex-hf-20260101-000000"
SECOND = "codex-git-20260102-000000"
THIRD = "codex-hf-20260103-000000"
DATASET = "fixture/session-backups"


class HuggingFaceSnapshots(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.config = Config(
            root / "formal", root / "test", root / "rollback", root / "cache",
            DATASET, "main", 1, 0,
        )
        self.config.formal.mkdir()
        self.repo = HuggingFaceRepository(self.config)
        self.repo.api = Mock()
        self.repo.api.dataset_info.return_value = SimpleNamespace(private=True, sha=HEAD)

    def test_reuses_existing_checkout_with_inert_git_metadata(self):
        (self.repo.path / ".git").mkdir(parents=True)
        self.repo.check_cache_location()

    def test_choose_latest_or_find_expired_snapshot_at_its_commit(self):
        self.repo.api.list_repo_tree.return_value = [
            SimpleNamespace(path=FIRST + "-file", blob_id="c" * 40),
            SimpleNamespace(path=SECOND),
        ]
        self.repo.api.list_repo_commits.return_value = [
            SimpleNamespace(commit_id=HEAD),
            SimpleNamespace(commit_id=INTERMEDIATE),
            SimpleNamespace(commit_id=PARENT),
        ]
        class MissingSnapshot(RemoteEntryNotFoundError):
            def __init__(self):
                Exception.__init__(self, "Snapshot is absent from this revision.")

        self.repo.api.get_paths_info.side_effect = [
            MissingSnapshot(), [SimpleNamespace(path=FIRST)],
        ]

        self.assertEqual(self.repo.select(None), (HEAD, SECOND))
        self.assertEqual(self.repo.select(SECOND), (HEAD, SECOND))
        self.assertEqual(self.repo.select(FIRST), (PARENT, FIRST))
        self.assertEqual(self.repo.api.get_paths_info.call_count, 2)
        self.assertEqual(
            [call.kwargs["revision"] for call in self.repo.api.get_paths_info.call_args_list],
            [INTERMEDIATE, PARENT],
        )

    def test_old_and_new_names_use_timestamp_order(self):
        self.repo.api.list_repo_tree.return_value = [SimpleNamespace(path=name) for name in (THIRD, SECOND, FIRST)]
        self.assertEqual(self.repo.names(HEAD), [FIRST, SECOND, THIRD])
        self.assertEqual(self.repo.select(None), (HEAD, THIRD))
        self.assertEqual(self.repo.select(SECOND), (HEAD, SECOND))

    def test_existing_receipt_reuses_legacy_pinned_directory(self):
        legacy = self.repo.path / ".pinned" / DATASET / HEAD / SECOND
        legacy.mkdir(parents=True)
        self.config.test.mkdir()
        pin(self.repo, HEAD, SECOND, self.config.test)
        repo, receipt = provenance(self.config)
        self.assertEqual(receipt["commit"], HEAD)
        self.assertEqual(repo.pinned_snapshot(HEAD, SECOND), legacy)

    def test_download_cleanup_does_not_replace_validation_error(self):
        scratch = Mock(name="scratch")
        scratch.name = str(self.repo.path / ".download-fixture")
        scratch.cleanup.side_effect = OSError("cleanup failed")
        with patch("hf_snapshot_repository.TemporaryDirectory", return_value=scratch):
            with self.assertRaisesRegex(ValueError, "validation failed") as caught:
                with download_staging(self.repo.path):
                    raise ValueError("validation failed")
        self.assertIn("cleanup failed", caught.exception.__notes__[0])

    def test_download_reports_wrapped_hub_failure_without_request_details(self):
        cause = OSError("private request URL")
        cause.response = SimpleNamespace(status_code=503)
        error = LocalEntryNotFoundError("Not cached")
        error.__cause__ = cause
        self.repo.api.list_repo_tree.return_value = [
            SimpleNamespace(path=f"{FIRST}/{path}", blob_id="a" * 40) for path in SESSION_FILES
        ]
        pinned = self.repo.pinned_snapshot(HEAD, FIRST)
        with patch("huggingface_hub.snapshot_download", side_effect=error):
            with self.assertRaises(LocalEntryNotFoundError) as caught:
                self.repo.download(HEAD, FIRST, pinned)
        self.assertEqual(caught.exception.__notes__, [
            f"Hugging Face download of {FIRST} failed (OSError, HTTP 503).",
        ])
        self.assertFalse(pinned.exists())

    @unittest.skipUnless(os.name == "nt", "Windows long paths")
    def test_download_validates_and_cleans_long_paths_then_extracts_short_cache(self):
        from huggingface_hub._local_folder import get_local_download_paths

        self.repo.path /= "nested-" + "x" * 48
        self.repo.path.mkdir(parents=True)
        segment = "00000000-0000-0000-0000-000000000000"
        rollout = f"sessions/2026/01/01/rollout-2026-01-01T00-00-00-{segment}_{segment}.jsonl.zst"
        required = [*SESSION_FILES, rollout]
        data = b"fixture"
        blob_id = hashlib.sha1(b"blob 7\0" + data, usedforsecurity=False).hexdigest()
        self.repo.api.list_repo_tree.return_value = [
            SimpleNamespace(path=f"{THIRD}/{path}", blob_id=blob_id, lfs=None, size=len(data))
            for path in required
        ]

        def download(_repo, *, local_dir, **kwargs):
            self.assertEqual(local_dir.parent, filesystem_path(self.repo.path))
            self.assertEqual(kwargs["revision"], HEAD)
            for path in [*required, "ignored.txt"]:
                entry = get_local_download_paths(local_dir, f"{THIRD}/{path}")
                entry.file_path.write_bytes(data)
                entry.metadata_path.write_bytes(data)
                if path == rollout:
                    self.assertGreater(len(str(entry.metadata_path).removeprefix("\\\\?\\")), 260)

        staging = self.config.test
        staging.mkdir()
        pinned = self.repo.pinned_snapshot(HEAD, THIRD)
        self.addCleanup((filesystem_path(pinned) / rollout).unlink, missing_ok=True)
        with patch("huggingface_hub.snapshot_download", side_effect=download) as mocked:
            self.repo.api.list_repo_tree.return_value[-1].blob_id = "0" * 40
            with self.assertRaisesRegex(ValueError, "failed integrity validation"):
                self.repo.extract(HEAD, THIRD, staging)
            self.assertFalse(pinned.exists())
            self.assertEqual(list(self.repo.path.glob(".download-*")), [])
            self.repo.api.list_repo_tree.return_value[-1].blob_id = blob_id
            extracted = self.repo.extract(HEAD, THIRD, staging)
            self.assertEqual(mocked.call_count, 2)
        self.assertEqual(pinned.parent, self.repo.path / ".pinned")
        self.assertEqual((filesystem_path(pinned) / rollout).read_bytes(), data)
        self.assertEqual((extracted / rollout).read_bytes(), data)
        self.assertFalse((extracted / "ignored.txt").exists())
        self.assertEqual(list(self.repo.path.glob(".download-*")), [])

    @unittest.skipUnless(find_spec("huggingface_hub"), "huggingface_hub not installed")
    def test_backup_uploads_file_over_100_mib_and_keeps_previous_copy_on_failure(self):
        def copy(_formal, snapshot):
            snapshot.mkdir()
            with (snapshot / "thread_history_1.sqlite").open("wb") as output:
                output.truncate(101 * 1024**2)
            return True

        self.repo.api.list_repo_tree.return_value = [SimpleNamespace(path=SECOND)]
        previous = self.repo.path / "latest" / SECOND
        previous.mkdir(parents=True)
        self.repo.api.create_commit.side_effect = OSError("upload failed")
        with (
            patch("backup_codex_sessions.HuggingFaceRepository", return_value=self.repo),
            patch("backup_codex_sessions.copy_snapshot", side_effect=copy),
            patch.object(Config, "timestamp", return_value=THIRD.removeprefix("codex-hf-")),
        ):
            with self.assertRaisesRegex(OSError, "upload failed"):
                backup(self.config)
            self.assertTrue(previous.is_dir())
            self.repo.api.create_commit.side_effect = None
            backup(self.config)

        options = self.repo.api.create_commit.call_args.kwargs
        self.assertEqual(options["parent_commit"], HEAD)
        self.assertEqual([op.path_in_repo for op in options["operations"]],
                         [f"{THIRD}/thread_history_1.sqlite", SECOND])
        self.assertIs(options["operations"][1].is_folder, True)
        self.assertFalse(previous.exists())
        self.assertEqual((previous.parent / THIRD / "thread_history_1.sqlite").stat().st_size, 101 * 1024**2)
