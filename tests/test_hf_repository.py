"""Exercise snapshot selection, retention and large-file publishing for HF."""

import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backup_codex_sessions import backup
from huggingface_hub.errors import RemoteEntryNotFoundError
from codex_session_common import Config
from hf_snapshot_repository import HuggingFaceRepository

HEAD = "a" * 40
PARENT = "b" * 40
INTERMEDIATE = "c" * 40
FIRST = "codex-git-20260101-000000"
SECOND = "codex-git-20260102-000000"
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

    @unittest.skipUnless(find_spec("huggingface_hub"), "huggingface_hub not installed")
    def test_backup_uploads_file_over_100_mib_and_keeps_previous_copy_on_failure(self):
        def copy(_formal, snapshot):
            snapshot.mkdir()
            with (snapshot / "thread_history_1.sqlite").open("wb") as output:
                output.truncate(101 * 1024**2)
            return True

        self.repo.api.list_repo_tree.return_value = [SimpleNamespace(path=FIRST)]
        previous = self.repo.path / "latest" / FIRST
        previous.mkdir(parents=True)
        self.repo.api.create_commit.side_effect = OSError("upload failed")
        with (
            patch("backup_codex_sessions.HuggingFaceRepository", return_value=self.repo),
            patch("backup_codex_sessions.copy_snapshot", side_effect=copy),
            patch.object(Config, "timestamp", return_value=SECOND.removeprefix("codex-git-")),
        ):
            with self.assertRaisesRegex(OSError, "upload failed"):
                backup(self.config)
            self.assertTrue(previous.is_dir())
            self.repo.api.create_commit.side_effect = None
            backup(self.config)

        options = self.repo.api.create_commit.call_args.kwargs
        self.assertEqual(options["parent_commit"], HEAD)
        self.assertEqual([op.path_in_repo for op in options["operations"]],
                         [f"{SECOND}/thread_history_1.sqlite", FIRST])
        self.assertIs(options["operations"][1].is_folder, True)
        self.assertFalse(previous.exists())
        self.assertEqual((previous.parent / SECOND / "thread_history_1.sqlite").stat().st_size, 101 * 1024**2)
