"""Identity, recovery and local usage contracts. Every test owns its temporary bank."""
import argparse
import shutil
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import consolidate
import memory_tool as mt


class IdentityTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.bank = self.root / "bank"
        self.bank.mkdir()
        stack.enter_context(self.use_bank(self.bank))

    def use_bank(self, bank):
        stack = ExitStack()
        for obj, name, value in ((mt, "BANK_DIR", str(bank)), (mt, "INDEX_DB", str(bank / "INDEX.db")),
                                 (mt, "_CONFINED", False), (mt, "_USAGE_SIGNALS", None),
                                 (consolidate, "BANK_DIR", str(bank))):
            stack.enter_context(patch.object(obj, name, value))
        return stack

    def query(self, sql, args=()):
        with closing(mt.get_conn()) as conn:
            mt.init_schema(conn)
            return conn.execute(sql, args).fetchall()

    def create(self, body="First original assertion", title="original", **kw):
        return mt.capture_entry(body, title, category="knowledge", **kw)["path"]

    def snapshot(self, rel):
        return mt.parse_frontmatter((Path(mt.BANK_DIR) / rel).read_text(encoding="utf-8"))[0]

    def test_legacy_index_upgrade_keeps_usage_and_cleans_orphans(self):
        rel = "knowledge/legacy.md"
        fp = self.bank / rel
        fp.parent.mkdir()
        fp.write_text("---\ntitle: legacy\nstatus: active\n---\nold material", encoding="utf-8")
        with closing(sqlite3.connect(mt.INDEX_DB)) as conn:
            conn.execute("""CREATE TABLE entries(id INTEGER PRIMARY KEY, uid TEXT UNIQUE,path TEXT,title TEXT,
                tags TEXT,category TEXT,confidence TEXT,verified_at TEXT,hits INTEGER,status TEXT,source TEXT,
                updated_at TEXT,summary TEXT,secret INTEGER,last_accessed TEXT)""")
            conn.execute("INSERT INTO entries(id,uid,path,hits,last_accessed) VALUES(11,?,?,19,'yesterday')",
                         (mt._legacy_uid(rel), rel))
            conn.execute("CREATE VIRTUAL TABLE entries_fts USING fts5(title,body)")
            conn.execute("INSERT INTO entries_fts(rowid,title) VALUES(99,'orphan')")
            conn.commit()
        self.assertEqual(self.query("SELECT id,hits,last_accessed,shown,opened,last_opened FROM entries"),
                         [(11, 19, "yesterday", 0, 0, "")])
        self.assertEqual(self.query("SELECT rowid FROM entries_fts"), [])
        mt.rebuild_index(False, strict=True)
        mt.record_opened(rel)
        mt.mutate_entry(mt._legacy_uid(rel), {"pinned": True})
        mt.mutate_entry(rel, {"confidence": "low"})
        mt.rebuild_index(False, strict=True)
        self.assertEqual(self.query("SELECT id,hits,opened,shown FROM entries"), [(11, 20, 1, 0)])
        self.assertEqual(self.query("SELECT rowid FROM entries_fts"), [(11,)])
        self.assertEqual(self.snapshot(rel)["entry_id"], mt.entry_identity({}, rel))

    def test_impressions_and_evaluation_never_count_as_open(self):
        rel = self.create()
        mt.search_items("original", bump_hits=False)
        self.assertEqual(self.query("SELECT shown,opened,hits,last_accessed FROM entries"), [(0, 0, 0, "")])
        mt.search_items("original")
        self.assertEqual(self.query("SELECT shown,opened,hits,last_accessed FROM entries"), [(1, 0, 1, "")])
        self.assertEqual(mt.usage_signals(refresh=True)[rel], (0, ""))
        mt.read_local_entry(rel)
        self.assertEqual(self.query("SELECT shown,opened,hits FROM entries"), [(1, 1, 2)])
        self.assertEqual(mt.usage_signals(refresh=True)[rel][0], 1)

    def test_each_crash_boundary_replays_exactly_one_successor(self):
        for phase in ("after_intent", "after_successor", "after_old", "before_index_commit"):
            with self.subTest(phase=phase):
                old = self.create(title=phase)
                operation = "correct-" + phase
                old_id = self.snapshot(old)["entry_id"]
                writes = []
                write = mt._write_markdown
                index = mt.index_file
                def failing_write(fp, meta, body):
                    if phase == "after_intent":
                        raise OSError("injected")
                    write(fp, meta, body)
                    writes.append(fp)
                    if (phase == "after_successor" and len(writes) == 1 or
                            phase == "after_old" and len(writes) == 2):
                        raise OSError("injected")
                def failing_index(conn, fp, meta, body):
                    if phase == "before_index_commit" and meta.get("entry_id") == old_id:
                        raise OSError("injected")
                    return index(conn, fp, meta, body)
                with patch.object(mt, "_write_markdown", failing_write), patch.object(mt, "index_file", failing_index):
                    with self.assertRaisesRegex(OSError, "injected"):
                        self.create("Corrected text", phase + "-next", supersedes=old, operation_id=operation)
                # Opening the database via a search recovers even without resubmitting the operation.
                mt.search_items("Corrected text", bump_hits=False)
                new_id = self.snapshot(old)["superseded_by"]
                retry = self.create("Corrected text", phase + "-next", supersedes=old_id, operation_id=operation)
                self.assertEqual(self.snapshot(retry)["entry_id"], new_id)
                self.assertEqual(self.snapshot(retry)["supersedes"], old_id)
                self.assertEqual(self.query("SELECT COUNT(*) FROM pending_corrections"), [(0,)])
                self.assertEqual(self.query("SELECT COUNT(*) FROM entries WHERE entry_id=?", (new_id,)), [(1,)])
                with self.assertRaises(ValueError):
                    self.create("Changed payload", phase + "-next", supersedes=old, operation_id=operation)
                with self.assertRaises(ValueError):
                    self.create("Competing replacement", phase + "-third", supersedes=old)

    def test_two_concurrent_retries_share_one_successor(self):
        old = self.create()
        def submit(_):
            return self.create("Concurrent replacement", "concurrent", supersedes=old, operation_id="nonce")
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(submit, range(8)))
        self.assertEqual(len(set(paths)), 1)
        self.assertEqual(self.query("SELECT COUNT(*) FROM entries"), [(2,)])
        with self.assertRaises(ValueError):
            self.create("Missing target", "bad", supersedes="knowledge/no-file.md")
        self.assertEqual(len(mt.all_entry_files()), 2)

    def test_promotion_across_devices_preserves_each_devices_usage_and_references(self):
        # An inbox-only correction is still eligible for local staging and later promotion.
        old = self.create()
        new = self.create("Corrected assertion", "successor", supersedes=old, operation_id="test")
        eid = self.snapshot(new)["entry_id"]
        mt.record_opened(new)
        second = self.root / "peer" / "bank"
        shutil.copytree(self.bank, second, ignore=shutil.ignore_patterns("*.db*"))
        with self.use_bank(second):
            mt.rebuild_index(False, strict=True)
            mt.record_opened(new)
            mt.record_opened(new)
        stats = consolidate.promote_inbox(consolidate.collect_entries(), verbose=False)
        self.assertEqual(stats["promoted"], 1)
        next_path = self.query("SELECT path FROM entries WHERE entry_id=?", (eid,))[0][0]
        self.assertEqual(mt.entry_rel_path(mt._resolve_entry_path(new)), next_path)
        self.assertEqual(mt.entry_rel_path(mt._resolve_entry_path(mt._legacy_uid(new))), next_path)
        self.assertEqual(self.query("SELECT opened FROM entries WHERE entry_id=?", (eid,)), [(1,)])
        (second / new).unlink()
        (second / next_path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.bank / next_path, second / next_path)
        with self.use_bank(second):
            mt.rebuild_index(False, strict=True)
            self.assertEqual(self.query("SELECT opened FROM entries WHERE entry_id=?", (eid,)), [(2,)])
            self.assertEqual(mt.entry_rel_path(mt._resolve_entry_path(new)), next_path)
            self.assertEqual(mt.entry_rel_path(mt._resolve_entry_path(self.snapshot(old)["superseded_by"])), next_path)
            self.assertEqual(self.create("Corrected assertion", "successor", supersedes=old,
                                         operation_id="test"), next_path)

    def test_shared_correction_retry_promotes_legacy_successor(self):
        old = self.create(stage="curated")
        corrected = "Corrected assertion"
        new = self.create(corrected, "successor", supersedes=old)
        self.assertFalse(mt.is_inbox(new))
        new_meta = self.snapshot(new)
        # Simulate a successor written to inbox by the previous implementation.
        previous = f"inbox/{Path(new).name}"
        (self.bank / previous).parent.mkdir(exist_ok=True)
        (self.bank / new).rename(self.bank / previous)
        mt.rebuild_index(False, strict=True)
        mt.record_opened(previous)
        retry = self.create(corrected, "successor", supersedes=old)
        self.assertEqual(retry, new)
        self.assertEqual(self.snapshot(retry)["entry_id"], new_meta["entry_id"])
        self.assertEqual(self.snapshot(old)["superseded_by"], new_meta["entry_id"])
        self.assertEqual(mt.entry_rel_path(mt._resolve_entry_path(previous)), retry)
        self.assertEqual(self.query("SELECT opened FROM entries WHERE path=?", (retry,)), [(1,)])

    def test_consolidate_repairs_legacy_chain_through_an_invalidated_inbox_entry(self):
        old = self.create(stage="curated")
        intermediate = self.create("Intermediate assertion", "intermediate", supersedes=old)
        newest = self.create("Latest assessment", "assessment", supersedes=intermediate)
        inbox = self.bank / "inbox"
        inbox.mkdir(exist_ok=True)
        for rel in (intermediate, newest):
            (self.bank / rel).rename(inbox / Path(rel).name)
        mt.rebuild_index(False, strict=True)
        stats = consolidate.run_auto(verbose=False)
        self.assertEqual(stats["inbox_promoted"], 2)
        self.assertEqual(self.snapshot(intermediate)["status"], "invalidated")
        self.assertEqual(mt.entry_rel_path(mt._resolve_entry_path(self.snapshot(old)["superseded_by"])),
                         intermediate)
        self.assertEqual(mt.entry_rel_path(mt._resolve_entry_path(self.snapshot(intermediate)["superseded_by"])),
                         newest)
        self.assertEqual(consolidate.run_auto(verbose=False)["inbox_promoted"], 0)

    def test_migration_preview_backup_and_idempotent_apply(self):
        a, b = self.bank / "knowledge" / "old.md", self.bank / "knowledge" / "successor.md"
        a.parent.mkdir()
        old_content = b"---\r\n# note\r\ntitle: previous\r\nsuperseded_by: inbox/successor.md\r\n---\r\noriginal body"
        a.write_bytes(old_content)
        b.write_bytes(b"---\ntitle: successor\n---\nbody")
        args = argparse.Namespace(apply=False, backup_dir=self.root / "backups")
        self.assertEqual(mt.cmd_migrate_identities(args), 0)
        self.assertEqual(a.read_bytes(), old_content)
        self.assertFalse(Path(mt.INDEX_DB).exists())
        args.apply = True
        mt.cmd_migrate_identities(args)
        backups = list(args.backup_dir.iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "knowledge/old.md").read_bytes(), old_content)
        self.assertIn(b"# note\r\n", a.read_bytes())
        self.assertTrue(a.read_bytes().endswith(b"original body"))
        self.assertEqual(self.snapshot("knowledge/old.md")["superseded_by"],
                         self.snapshot("knowledge/successor.md")["entry_id"])
        mt.cmd_migrate_identities(args)
        self.assertEqual(list(args.backup_dir.iterdir()), backups)


if __name__ == "__main__":
    unittest.main()
