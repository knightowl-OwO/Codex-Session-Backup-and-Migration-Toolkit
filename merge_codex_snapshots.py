"""Combine two pinned dataset snapshots into a normal session snapshot."""

import json
import os
import shutil
from hashlib import sha256
from pathlib import PureWindowsPath
from tempfile import TemporaryDirectory

from codex_session_common import (
    DATABASES, LOG_DIRECTORIES, backup_database, check_database, connect, directory_lock,
)
from hf_snapshot_repository import HuggingFaceRepository
from restore_client import digest
from restore_rollouts import Snapshot, log_bytes, records, update_indexes


STATE, HISTORY, CATALOG = DATABASES
THREAD_TABLES = {
    STATE: {"threads": "id", "guardian_review_feedback": "thread_id", "thread_attachments": "thread_id",
            "thread_dynamic_tools": "thread_id", "thread_read_receipts": "thread_id",
            "thread_spawn_edges": "child_thread_id", "session_model_ids": "session_id"},
    HISTORY: {table: "thread_id" for table in (
        "thread_turns", "thread_items", "thread_history_projection_state", "thread_realtime_items",
    )},
    CATALOG: {"local_thread_catalog": "thread_id", "thread_timeline_ledger": "thread_id"},
}
# These desktop records describe local services or UI state, not the log history being merged.
LOCAL_TABLES = {"active_chat_turns", "automation_runs", "automations", "inbox_items",
                "live_visualization_suggestions", "local_thread_catalog_scan_entries"}
OLDER_GROUP_COLUMNS = {"project_id", "thread_section_id", "section_position", "section_entered_at_ms"}


def logged_history(model, tid):
    thread = model.threads[tid]
    turns = {turn: [] for turn in thread.recorded_turns()}
    if not turns:
        # Some legacy logs do not identify turn boundaries. Require the same chain to deduplicate.
        return [(None, tuple(sha256(log_bytes(model.home / seg.path)).digest() for seg in thread.chain))]
    for index, seg in enumerate(thread.chain):
        stop = thread.chain[index + 1].start if index + 1 < len(thread.chain) else seg.start + len(seg.offsets) - 1
        for ordinal, (_, record) in enumerate(records(model.home / seg.path), seg.start):
            if ordinal >= stop:
                break
            payload = record["payload"]
            turn = payload.get("turn_id")
            if record["type"] != "event_msg" or turn not in turns:
                continue
            event = payload.get("type")
            if event == "item_completed":
                turns[turn].append(digest(payload["item"]))
            elif event in ("task_complete", "turn_aborted"):
                turns[turn].append(event)
    return list(turns.items())


def choose_threads(models):
    older, newer = models
    selected = dict.fromkeys(older.threads, 0)
    selected.update(dict.fromkeys(newer.threads, 1))
    conflicts = []
    for tid in sorted(older.threads.keys() & newer.threads.keys()):
        left, right = (logged_history(model, tid) for model in models)
        if left == right[:len(left)]:
            continue
        if right == left[:len(right)]:
            selected[tid] = 0
        else:
            conflicts.append(tid)
    if conflicts:
        raise ValueError("Diverged histories for thread IDs: " + ", ".join(conflicts))
    return selected


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def schema(db):
    return db.execute("SELECT type, name, replace(sql, char(13)||char(10), char(10)) "
                      "FROM sqlite_schema ORDER BY type, name").fetchall()


def required_schema(db):
    definitions = schema(db)
    unique = {row[0] for row in db.execute("""
        SELECT i.name FROM sqlite_schema s, pragma_index_list(s.name) i
        WHERE s.type='table' AND i."unique"=1
    """)}
    return [row for row in definitions if row[0] != "index" or row[1] in unique]


def validate_schemas(models):
    for name in DATABASES:
        with connect(models[0].home / name) as older, connect(models[1].home / name) as newer:
            definitions = required_schema(newer)
            if required_schema(older) != definitions:
                raise ValueError(f"The snapshot schemas differ for {name}. Back up both machines with compatible Codex versions.")
            known = set(THREAD_TABLES[name])
            if name == CATALOG:
                known |= LOCAL_TABLES
            for kind, table, _ in definitions:
                if kind != "table" or table.startswith("sqlite_") or table in known:
                    continue
                columns = {r[0] for r in newer.execute("SELECT name FROM pragma_table_info(?)", (table,))}
                foreign = {r[0] for r in newer.execute('SELECT "table" FROM pragma_foreign_key_list(?)', (table,))}
                if columns & {"thread_id", "session_id", "turn_id", "rollout_path"} or foreign & THREAD_TABLES[name].keys():
                    if name == STATE and table == "rollout_migration_skipped_rollouts":
                        continue  # App-server migration bookkeeping follows the newer snapshot.
                    raise ValueError(f"Unsupported history table in {name}: {table}")


def collect_segments(models, selected):
    segments = {}
    paths = {}
    for tid, side in sorted(selected.items()):
        for segment in models[side].threads[tid].chain:
            path = segment.path
            portable = path.as_posix().casefold()
            if any(PureWindowsPath(part).is_reserved() or part.endswith((".", " "))
                   or any(c in '<>:"|?*\\' or ord(c) < 32 for c in part) for part in path.parts):
                raise ValueError(f"Session path cannot be used on Windows: {path}")
            if portable in paths and paths[portable] != segment.key:
                raise ValueError(f"Session files collide on a case-insensitive filesystem: {path}")
            paths[portable] = segment.key
            if segment.key in segments:
                first_side, first = segments[segment.key]
                if first_side != side and (first.path != path or
                        sha256(log_bytes(models[first_side].home / first.path)).digest() !=
                        sha256(log_bytes(models[side].home / path)).digest()):
                    raise ValueError(f"Shared log segment {segment.key} differs between snapshots. "
                                     "Retain both inputs and resolve the related threads together.")
            else:
                segments[segment.key] = side, segment
    return segments


def copy_thread_rows(db, table, key, selected_ids, side, *, catalog=False):
    if not selected_ids:
        return
    name = quote(table)
    source = "older" if side == 0 else "newer"
    columns = [row[0] for row in db.execute("SELECT name FROM pragma_table_xinfo(?, 'main') WHERE hidden=0", (table,))]
    fields = ", ".join(map(quote, columns))
    # Project and section IDs are local to the newer snapshot's desktop layout.
    values = ", ".join("NULL" if side == 0 and table in {"threads", "local_thread_catalog"}
                       and col in OLDER_GROUP_COLUMNS else f"s.{quote(col)}" for col in columns)
    db.execute("DELETE FROM merge_ids")
    db.executemany("INSERT INTO merge_ids VALUES (?)", ((tid,) for tid in sorted(selected_ids)))
    local = "WHERE s.host_id = 'local'" if catalog else ""
    db.execute(f"INSERT INTO {name} ({fields}) SELECT {values} FROM {source}.{name} s "
               f"JOIN merge_ids m ON m.id = s.{quote(key)} {local}")


def merge_database(models, target, name, threads, segments, sessions):
    backup_database(models[1].home / name, target / name)
    with connect(target / name, "rw") as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        for alias, model in zip(("older", "newer"), models):
            db.execute(f"ATTACH DATABASE ? AS {alias}", ((model.home / name).as_uri() + "?mode=ro",))
        db.execute("BEGIN")
        db.execute("CREATE TEMP TABLE merge_ids(id TEXT PRIMARY KEY)")
        definitions = schema(db)
        tables = {table for kind, table, _ in definitions if kind == "table"}
        triggers = [(trigger, sql) for kind, trigger, sql in definitions if kind == "trigger"]
        for trigger, _ in triggers:
            db.execute(f"DROP TRIGGER {quote(trigger)}")
        for table, key in THREAD_TABLES[name].items():
            if table not in tables:
                continue
            catalog = name == CATALOG
            where = " WHERE host_id = 'local'" if catalog else ""
            db.execute(f"DELETE FROM {quote(table)}{where}")
            ids = segments if name == HISTORY else sessions if table == "session_model_ids" else threads
            for side in range(2):
                copy_thread_rows(db, table, key, ids[side], side, catalog=catalog)
        for _, sql in triggers:
            db.execute(sql)
        check_database(db, target / name)
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError(f"Merged rows contain unresolved database references in {name}")


def merge_index(models, target, selected):
    with (target / "session_index.jsonl").open("wb") as output:
        for side, model in enumerate(models):
            entries = {}
            with (model.home / "session_index.jsonl").open("rb") as source:
                for line in source:
                    if line.strip():
                        tid = json.loads(line)["id"]
                        if selected.get(tid) == side:
                            entries[tid] = line
            for line in entries.values():
                output.write(line if line.endswith(b"\n") else line + b"\n")


def build_snapshot(models, selected, target):
    validate_schemas(models)
    log_segments = collect_segments(models, selected)
    for name in LOG_DIRECTORIES:
        (target / name).mkdir(parents=True)
    threads, segments, sessions = [[set(), set()] for _ in range(3)]
    for tid, side in selected.items():
        threads[side].add(tid)
        sessions[side].add(tid)
    for key, (side, segment) in log_segments.items():
        path = target / segment.path
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(models[side].home / segment.path, path)
        segments[side].add(key)
        if segment.session:
            sessions[side].add(segment.session)
    for name in DATABASES:
        merge_database(models, target, name, threads, segments, sessions)
    merge_index(models, target, selected)
    merged = Snapshot(target)
    if merged.threads.keys() != selected.keys():
        raise ValueError("Merged session IDs differ from the merge plan")
    update_indexes(merged, target)
    return merged


def merge(config):
    os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "120")
    os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "60")
    repo = HuggingFaceRepository(config)
    with directory_lock(repo.path):
        repo.check_cache_location()
        head = repo.head()
        names = repo.names(head)[-2:]
        if len(names) < 2:
            raise ValueError("Merge needs two snapshots on the configured private dataset branch.")
        print(f"Merging {names[0]} and {names[1]} at {head}", flush=True)
        repo.path.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".merge-", dir=repo.path) as temp:
            work = repo.path / os.path.basename(temp)
            models = [Snapshot(repo.extract(head, name, work)) for name in names]
            selected = choose_threads(models)
            target = work / f"codex-hf-{config.timestamp()}"
            build_snapshot(models, selected, target)
            print(f"Merged {len(selected)} threads.")
            print(f"Latest local snapshot: {repo.publish(target, parent=head, retain_inputs=True)}")
