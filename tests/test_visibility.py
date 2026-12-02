"""Regression tests for disclosure and revocation using an isolated synthetic bank."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_preload as bp
import build_summary as bs
import consolidate
import daemon
import memory_tool as mt


class VisibilityTests(unittest.TestCase):
    def setUp(self):
        self.cleanup = contextlib.ExitStack()
        self.addCleanup(self.cleanup.close)
        root = Path(self.cleanup.enter_context(tempfile.TemporaryDirectory()))
        self.bank = root / "bank"
        self.bank.mkdir()
        self.summary = root / "PRELOAD_SUMMARY.md"
        self.preload = root / "PRELOAD.md"
        for module, values in (
            (mt, dict(BANK_DIR=str(self.bank), INDEX_DB=str(self.bank / "INDEX.db"),
                      CONFIG_PATH=str(root / "config.json"), _CONFINED=False)),
            (bs, dict(SUMMARY_PATH=str(self.summary))), (bp, dict(PRELOAD_PATH=str(self.preload))),
        ):
            self.cleanup.enter_context(patch.multiple(module, **values))
        self.alpha = self.make("alpha-payload")
        self.beta = self.make("beta-payload")
        mt.rebuild_index(verbose=False)

    def make(self, label, **changes):
        rel = f"user/{label}.md"
        meta = dict(title=label, status="active", secret=False, category="user", pinned=True,
                    type="preference", tags=[label], applies_to=label, updated_at=mt.now_str())
        meta.update(changes)
        fp = self.bank / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(mt.build_frontmatter(meta, f"synthetic body {label}"), encoding="utf-8")
        return rel

    def output(self, function, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            function(*args)
        return out.getvalue()

    def test_stale_index_cards_and_confirmed_get(self):
        self.make("alpha-payload", secret=True)
        cards = daemon._daemon_search("synthetic")
        self.assertNotIn("alpha-payload", json.dumps(cards))
        ref = next(card["path"] for card in cards if card["secret"])
        for as_json in (True, False):
            args = SimpleNamespace(query="synthetic", limit=10, category=None, tag=None,
                                   synthesize=False, json=as_json)
            self.assertNotIn("alpha-payload", self.output(mt.cmd_search, args))
        self.assertNotIn("alpha-payload", daemon.feishu_handle_message("查：synthetic"))
        self.assertNotIn("alpha-payload", self.output(mt.cmd_list, SimpleNamespace(category=None, status=None)))
        for force in (False, "false", 1):
            with self.assertRaises(SystemExit):
                daemon._daemon_get(ref, force)
        self.assertNotIn("alpha-payload", self.output(mt.cmd_get, SimpleNamespace(id=ref, force=False)))
        self.assertIn("alpha-payload", daemon._daemon_get(ref, True)["content"])
        self.make("alpha-payload", status="invalidated")
        self.assertEqual([self.beta], [card["path"] for card in mt.search_items("synthetic")])

    def test_final_model_payload_after_relabel(self):
        hits = mt.search_items("synthetic")
        self.make("alpha-payload", secret=True)
        def response(request, **_):
            content = json.loads(request.data)["messages"][0]["content"]
            self.assertNotIn("alpha-payload", content)
            self.assertIn("beta-payload", content)
            return io.BytesIO(b'{"choices":[{"message":{"content":"synthetic answer"}}]}')
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "testing"}), patch("urllib.request.urlopen", side_effect=response) as call:
            self.assertIn("synthetic answer", self.output(mt._synthesize, "question", hits))
            self.assertEqual(daemon._daemon_synthesize("question", hits), "synthetic answer")
            self.assertEqual(call.call_count, 2)
            (self.bank / self.beta).unlink()
            daemon._daemon_synthesize("question", hits)
            self.assertEqual(call.call_count, 2)

    def test_summary_withdrawal_and_empty_bank(self):
        bp.build_preload(verbose=False)
        for file in (self.summary, self.preload):
            self.assertIn("alpha-payload", file.read_text(encoding="utf-8"))
        mt.mutate_entry(self.alpha, {"status": "archived"})
        self.assertNotIn("alpha-payload", self.summary.read_text(encoding="utf-8"))
        self.assertIn("beta-payload", self.summary.read_text(encoding="utf-8"))
        (self.bank / self.beta).unlink()
        self.assertTrue(bs.is_stale())
        bp.build_preload(verbose=False)
        for file in (self.summary, self.preload):
            self.assertNotIn("beta-payload", file.read_text(encoding="utf-8"))
        self.assertTrue(bs._existing_summary_ok())
        self.assertIn("暂无记录", self.summary.read_text(encoding="utf-8"))

    def test_stale_draft_tamper_and_unavailable_model(self):
        draft = bs.build_summary(offline=True)
        bs.write_summary(draft)
        self.summary.write_text(self.summary.read_text(encoding="utf-8") + "tampered", encoding="utf-8")
        self.assertFalse(bs._existing_summary_ok())
        self.make("alpha-payload", secret=True)
        with patch.object(bs, "_call_llm", return_value=None):
            replacement = bs.build_summary()
        self.assertNotIn("alpha-payload", replacement)
        bs.write_summary(draft)
        self.assertNotIn("alpha-payload", self.summary.read_text(encoding="utf-8"))
        self.assertNotIn("tampered", self.summary.read_text(encoding="utf-8"))
        with patch.object(bs, "_call_llm", return_value=None):
            self.assertIsNone(bs.build_summary())
        manifest = Path(str(self.summary) + ".manifest.json")
        manifest.unlink()
        self.assertFalse(bs._existing_summary_ok())
        bp.build_preload(verbose=False)
        self.assertTrue(bs._existing_summary_ok())

    def test_summary_and_skill_model_inputs(self):
        self.make("alpha-payload", secret=True, category="patterns", tags=["example"])
        self.make("beta-payload", category="patterns", tags=["example"])
        (self.bank / "CANDIDATES.md").write_text("| 1 | example | pending |", encoding="utf-8")
        with patch.object(consolidate, "BANK_DIR", str(self.bank)), patch.object(consolidate, "call_llm", return_value=None) as call:
            consolidate.gen_drafts("testing", "unused", "unused", verbose=False)
            prompt = call.call_args.args[3]
            self.assertNotIn("alpha-payload", prompt)
            self.assertIn("beta-payload", prompt)
        with patch.object(bs, "_call_llm", return_value=None) as call:
            bs.build_summary()
            self.assertNotIn("alpha-payload", call.call_args.args[0])
            self.assertIn("beta-payload", call.call_args.args[0])

    def test_scope_and_inflight_model_response(self):
        old = bs.build_summary(offline=True)
        def withdraw(_):
            self.make("alpha-payload", tags=["scope:device", "device:other-test-device"])
            return old
        with patch.object(bs, "_call_llm", side_effect=withdraw):
            draft = bs.build_summary()
        self.assertNotIn("alpha-payload", draft)
        self.assertIn("beta-payload", draft)


if __name__ == "__main__":
    unittest.main()
