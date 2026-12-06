"""Merge snapshots with real rollout chains and both platform path formats."""

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

import codex_session_migrate as cli
from codex_session_common import Config, DATABASES
from hf_snapshot_repository import HuggingFaceRepository
from merge_codex_snapshots import build_snapshot, choose_threads, merge
from restore_rollouts import Snapshot
from restore_snapshot import provenance
from test_restore import ARCHIVE, LIVE, WINDOWS, database, fixture


OLDER = "codex-git-20260101-000000"
NEWER = "codex-hf-20260102-000000"
MERGED = "codex-hf-20260103-000000"
COMMIT = "a" * 40
PUBLISHED = "b" * 40
LINUX = "/home/fixture/project"


def retain_thread(home, keep):
    model = Snapshot(home)
    remove = next(tid for tid in model.threads if tid != keep)
    keys = [s.key for s in model.threads[remove].chain]
    with database(home / DATABASES[0]) as db:
        db.execute("DELETE FROM threads WHERE id=?", (remove,))
    with database(home / DATABASES[1]) as db:
        for table in ("thread_turns", "thread_items", "thread_history_projection_state"):
            db.executemany(f"DELETE FROM {table} WHERE thread_id=?", [(k,) for k in keys])
    with database(home / DATABASES[2]) as db:
        db.execute("DELETE FROM local_thread_catalog WHERE thread_id=?", (remove,))
    for s in model.threads[remove].chain:
        (home / s.path).unlink()
    index = home / "session_index.jsonl"
    lines = [line for line in index.read_bytes().splitlines(keepends=True) if json.loads(line)["id"] == keep]
    index.write_bytes(b"".join(lines))


class MergeSnapshots(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def inputs(self, binary=None):
        older, newer = (self.root / "windows", self.root / "linux")
        fixture(older, workspace=WINDOWS, binary=binary)
        fixture(newer, workspace=LINUX, binary=binary)
        retain_thread(older, LIVE)
        retain_thread(newer, ARCHIVE)
        model = Snapshot(newer)
        with database(newer / DATABASES[0]) as db:
            db.execute("UPDATE threads SET rollout_path=? WHERE id=?",
                       (str(PurePosixPath("/home/fixture/.codex") / model.threads[ARCHIVE].path.as_posix()), ARCHIVE))
        return [Snapshot(older), Snapshot(newer)]

    def test_deduplication_uses_order_and_contents_not_timestamp(self):
        older, newer = self.root / "older", self.root / "newer"
        fixture(older, workspace=WINDOWS)
        fixture(newer, workspace=LINUX)
        self.assertEqual(choose_threads([Snapshot(older), Snapshot(newer)]), {LIVE: 1, ARCHIVE: 1})

        model = Snapshot(newer)
        chain = model.threads[LIVE].chain
        (newer / chain[-1].path).unlink()
        with database(newer / DATABASES[0]) as db:
            db.execute("UPDATE threads SET rollout_path=? WHERE id=?", (str(newer / chain[-2].path), LIVE))
        self.assertEqual(choose_threads([Snapshot(older), Snapshot(newer)]), {LIVE: 0, ARCHIVE: 1})

        log = older / Snapshot(older).threads[LIVE].chain[0].path
        log.write_bytes(log.read_bytes().replace(b"Fixture turn 400", b"Changed turn 400"))
        with self.assertRaisesRegex(ValueError, f"Diverged histories.*{LIVE}"):
            choose_threads([Snapshot(older), Snapshot(newer)])

    def test_output_retains_portable_log_chains_and_original_workspaces(self):
        older, newer = self.inputs()
        with database(newer.home / DATABASES[2]) as db:
            db.execute("CREATE INDEX catalog_by_title ON local_thread_catalog(display_title)")
        out = self.root / MERGED
        result = build_snapshot([older, newer], {LIVE: 0, ARCHIVE: 1}, out)
        self.assertEqual(set(result.threads), {LIVE, ARCHIVE})
        self.assertEqual(result.threads[LIVE].cwd, WINDOWS)
        self.assertEqual(result.threads[ARCHIVE].cwd, LINUX)
        self.assertTrue(result.threads[ARCHIVE].archived)
        self.assertEqual(result.catalog[("local", LIVE)][1], WINDOWS)
        self.assertEqual(result.threads[LIVE].recorded_turns(), older.threads[LIVE].recorded_turns())
        self.assertEqual(result.threads[ARCHIVE].recorded_turns(), newer.threads[ARCHIVE].recorded_turns())
        for model in (older, newer):
            for path in model.segments:
                self.assertEqual((model.home / path).read_bytes(), (out / path).read_bytes())
        self.assertEqual({item["source"] for item in result.plan()}, {WINDOWS, LINUX})

    def test_incompatible_tables_fail_before_creating_output(self):
        older, newer = self.inputs()
        with database(older.home / DATABASES[0]) as db:
            db.execute("ALTER TABLE threads ADD COLUMN incompatible TEXT")
        out = self.root / MERGED
        with self.assertRaisesRegex(ValueError, "schemas differ"):
            build_snapshot([older, newer], {LIVE: 0, ARCHIVE: 1}, out)
        self.assertFalse(out.exists())

    def test_conflicts_do_not_publish(self):
        config = self.config()
        repo = Mock(path=config.checkout)
        repo.head.return_value = COMMIT
        repo.names.return_value = [OLDER, NEWER]
        older, newer = self.root / OLDER, self.root / NEWER
        fixture(older)
        fixture(newer)
        log = newer / Snapshot(newer).threads[LIVE].chain[-1].path
        log.write_bytes(log.read_bytes().replace(b"Fixture turn 402", b"Changed turn 402"))
        repo.extract.side_effect = [older, newer]
        with patch("merge_codex_snapshots.HuggingFaceRepository", return_value=repo):
            with self.assertRaisesRegex(ValueError, "Diverged histories"):
                merge(config)
        repo.publish.assert_not_called()
        self.assertEqual(list(config.checkout.glob(".merge-*")), [])

    def test_minimum_inputs_are_checked_before_download(self):
        config = self.config()
        repo = Mock(path=config.checkout)
        repo.head.return_value = COMMIT
        repo.names.return_value = [NEWER]
        with (patch.dict(os.environ, clear=True),
              patch("merge_codex_snapshots.HuggingFaceRepository", return_value=repo)):
            with self.assertRaisesRegex(ValueError, "needs two snapshots"):
                merge(config)
            self.assertEqual(os.environ["HF_HUB_DOWNLOAD_TIMEOUT"], "120")
            self.assertEqual(os.environ["HF_HUB_ETAG_TIMEOUT"], "60")
        repo.extract.assert_not_called()
        repo.publish.assert_not_called()

    def config(self):
        return Config(self.root / "formal", self.root / "test", self.root / "backups",
                      self.root / "cache", "fixture/session-backups", "main", 1, 0)

    @unittest.skipUnless(os.environ.get("CODEX_TEST_APP_SERVER"), "set CODEX_TEST_APP_SERVER for offline client verification")
    def test_upload_then_prepare_repair_and_check(self):
        binary = os.environ["CODEX_TEST_APP_SERVER"]
        models = self.inputs(binary=binary)
        config = self.config()
        config.formal.mkdir()
        (config.formal / "config.toml").touch()
        cache = {OLDER: models[0].home, NEWER: models[1].home}
        repo = HuggingFaceRepository(config)
        repo.api = Mock()
        repo.api.dataset_info.return_value = SimpleNamespace(private=True, sha=COMMIT)

        def listing(_repo, *, revision, path_in_repo=None, **_kwargs):
            if path_in_repo is None:
                return [SimpleNamespace(path=name) for name in cache]
            files = []
            for path in sorted(cache[path_in_repo].rglob("*")):
                if path.is_file():
                    data = path.read_bytes()
                    blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
                    relative = path.relative_to(cache[path_in_repo]).as_posix()
                    files.append(SimpleNamespace(path=f"{path_in_repo}/{relative}", blob_id=blob, size=len(data), lfs=None))
            return files

        def download(_repo, *, local_dir, allow_patterns, **_kwargs):
            name = allow_patterns.removesuffix("/**")
            shutil.copytree(cache[name], local_dir / name)

        def upload(_repo, *, operations, parent_commit, **_kwargs):
            self.assertEqual(parent_commit, COMMIT)
            self.assertTrue(all(op.path_in_repo.startswith(MERGED + "/") for op in operations))
            self.assertTrue(all(hasattr(op, "path_or_fileobj") for op in operations))
            repo.api.dataset_info.return_value.sha = PUBLISHED
            cache[MERGED] = config.checkout / "latest" / MERGED

        repo.api.list_repo_tree.side_effect = listing
        repo.api.create_commit.side_effect = upload
        map_path = self.root / "mapping.json"
        map_path.write_text(json.dumps({WINDOWS: None, LINUX: None}), encoding="utf-8")
        with (patch("merge_codex_snapshots.HuggingFaceRepository", return_value=repo),
              patch("codex_session_migrate.HuggingFaceRepository", return_value=repo),
              patch("codex_session_migrate.DEFAULT_CONFIG", self.root / "config.toml"),
              patch("codex_session_migrate.load_config", return_value=config),
              patch("huggingface_hub.snapshot_download", side_effect=download),
              patch.object(Config, "timestamp", return_value=MERGED.removeprefix("codex-hf-"))):
            cli.main(["merge"])
            repo.api.create_commit.assert_called_once()
            cli.main(["prepare"])
            self.assertEqual(provenance(config)[1]["snapshot"], MERGED)
            self.assertEqual(provenance(config)[1]["commit"], PUBLISHED)
            cli.run(SimpleNamespace(action="repair", plan=False, test_home=config.test,
                                    map=map_path, app_server=binary), config, None)
            cli.run(SimpleNamespace(action="test", check_only=True, app_server=binary), config, None)
            marker = cli.validate_test_marker(config)
            self.assertEqual(set(marker["threads"]), {LIVE, ARCHIVE})
            self.assertFalse(marker["launched"])

