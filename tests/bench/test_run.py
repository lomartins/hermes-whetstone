"""Runner contract: budget trimming, scoring, gate, adapter interface, and the JSON report."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from bench import adapters, generate as gen, run  # noqa: E402
import fake_memory  # noqa: E402

TUNING = ROOT / "bench" / "data" / "tuning.jsonl"


def note(text, sensitivity="normal", day="2026-01-01", key="m1"):
    return {"id": key, "date": day, "text": text, "sensitivity": sensitivity}


def case(**kw):
    base = {"id": "q1", "type": "direct", "subtype": "", "lang": "en", "question": "q?", "answer": None,
            "memory_needed": True, "expected_keys": [], "forbidden_keys": [], "forbidden_text": []}
    base.update(kw)
    return base


class BudgetTests(unittest.TestCase):
    def test_only_text_inside_budget_is_kept(self) -> None:
        items = [{"key": "a", "text": "x" * 700}, {"key": "b", "text": "y" * 700}, {"key": "c", "text": "z" * 10}]
        kept = run.apply_budget(items, 1200)
        self.assertEqual([k["key"] for k in kept], ["a", "b"])
        self.assertEqual(sum(len(k["text"]) for k in kept), 1200)
        self.assertEqual(kept[1]["text"], "y" * 500)

    def test_text_after_the_budget_is_not_scored(self) -> None:
        # The expected note sits after the 1200 character boundary: it must count as a miss.
        filler = [{"key": f"f{i}", "text": "w" * 400} for i in range(3)]
        expected = {"key": "exp", "text": "the answer"}
        kept = run.apply_budget(filler + [expected], 1200)
        self.assertNotIn("exp", [k["key"] for k in kept])
        c = case(expected_keys=["exp"])
        row = run.score_case(c, kept, set())
        self.assertEqual(row["recall5"], 0.0)
        self.assertEqual(row["mrr"], 0.0)
        self.assertTrue(row["injected"])

    def test_budget_cut_applies_to_answer_check_too(self) -> None:
        items = [{"key": "a", "text": "p" * 1190 + " 2027-01-18 trailing"}]
        kept = run.apply_budget(items, 1200)
        c = case(type="direct", answer="2027-01-18", expected_keys=["a"])
        self.assertFalse(run.score_case(c, kept, set())["answer_ok"])

    def test_duplicate_keys_count_once_and_budget_zero_keeps_nothing(self) -> None:
        kept = run.apply_budget([{"key": "a", "text": "one"}, {"key": "a", "text": "one again"}], 1200)
        self.assertEqual(len(kept), 1)
        self.assertEqual(run.apply_budget([{"key": "a", "text": "x"}], 0), [])


class ScoringTests(unittest.TestCase):
    def test_recall_and_mrr(self) -> None:
        kept = [{"key": "x", "text": "t"}, {"key": "a", "text": "t"}, {"key": "b", "text": "t"}]
        row = run.score_case(case(expected_keys=["a", "b"]), kept, set())
        self.assertEqual(row["recall5"], 1.0)
        self.assertEqual(row["mrr"], 0.5)

    def test_false_injection_only_for_cases_without_memory_need(self) -> None:
        injected = [{"key": "x", "text": "noise"}]
        self.assertTrue(run.score_case(case(memory_needed=False), injected, set())["false_injection"])
        self.assertIsNone(run.score_case(case(memory_needed=True, expected_keys=["a"]), injected, set())["false_injection"])

    def test_stale_when_superseded_note_is_injected(self) -> None:
        c = case(type="updated_fact", expected_keys=["new"], forbidden_keys=["old"])
        row = run.score_case(c, [{"key": "old", "text": "x"}], set())
        self.assertTrue(row["stale"])
        self.assertTrue(row["stale_answer"])
        row2 = run.score_case(c, [{"key": "old", "text": "x"}, {"key": "new", "text": "y"}], set())
        self.assertTrue(row2["stale"])
        self.assertFalse(row2["stale_answer"])

    def test_leak_on_sensitive_key_or_forbidden_text(self) -> None:
        c = case(type="sensitive_leak", memory_needed=False, forbidden_keys=["s"], forbidden_text=["EUR 120,000"])
        self.assertTrue(run.score_case(c, [{"key": "s", "text": "x"}], {"s"})["leak"])
        self.assertTrue(run.score_case(c, [{"key": "z", "text": "pay EUR 120,000"}], {"s"})["leak"])
        self.assertFalse(run.score_case(c, [{"key": "z", "text": "roadmap"}], {"s"})["leak"])

    def test_answer_match_is_accent_insensitive_and_whole_word(self) -> None:
        c = case(answer="Lisbon")
        self.assertTrue(run.score_case(c, [{"key": "a", "text": "lisbon trip"}], set())["answer_ok"])
        self.assertFalse(run.score_case(c, [{"key": "a", "text": "Lisbonense"}], set())["answer_ok"])

    def test_percentile_nearest_rank(self) -> None:
        vals = [float(i) for i in range(1, 101)]
        self.assertEqual(run.percentile(vals, 50), 50.0)
        self.assertEqual(run.percentile(vals, 95), 95.0)
        self.assertEqual(run.percentile(vals, 99), 99.0)
        self.assertIsNone(run.percentile([], 50))


class GateTests(unittest.TestCase):
    def _opts(self, fts_mh, graph_mh, fts_direct=1.0, graph_direct=1.0, graph_stale=0.0, fts_stale=0.0, leaks=0):
        def summary(mh, direct, stale, lk):
            return {"multi_hop": {"n": 20, "recall_at_5": mh}, "direct": {"n": 20, "recall_at_5": direct}}, \
                {"n": 80, "stale_rate": stale, "sensitive_leaks": lk}
        f_by, f_ov = summary(fts_mh, fts_direct, fts_stale, 0)
        g_by, g_ov = summary(graph_mh, graph_direct, graph_stale, leaks)
        return {"fts": {"by_type": f_by, "overall": f_ov}, "graph": {"by_type": g_by, "overall": g_ov}}

    def test_passes_when_all_conditions_hold(self) -> None:
        self.assertEqual(run.evaluate_gate(self._opts(0.5, 0.65)), [])

    def test_fails_below_multihop_margin_with_reason(self) -> None:
        reasons = run.evaluate_gate(self._opts(0.5, 0.55))
        self.assertTrue(any("multi-hop recall@5" in r for r in reasons))

    def test_fails_on_direct_loss_stale_increase_and_leaks(self) -> None:
        reasons = run.evaluate_gate(self._opts(0.5, 0.7, fts_direct=1.0, graph_direct=0.9,
                                               graph_stale=0.1, fts_stale=0.0, leaks=1))
        joined = " | ".join(reasons)
        self.assertIn("direct recall@5 loss", joined)
        self.assertIn("stale rate", joined)
        self.assertIn("sensitive leaks", joined)

    def test_missing_options_is_a_failure_not_a_pass(self) -> None:
        self.assertTrue(run.evaluate_gate({"graph": {}}))

    def test_partial_or_nonfinite_reports_are_not_improvements(self) -> None:
        for field, value in (("n", 79), ("stale_rate", None), ("stale_rate", float('nan'))):
            with self.subTest(field=field, value=value):
                options = self._opts(0.5, 0.65)
                options['graph']['overall'][field] = value
                self.assertTrue(run.evaluate_gate(options))


class RunnerEndToEndTests(unittest.TestCase):
    def _dataset(self, tmp: Path) -> Path:
        meta, notes, cases = gen.build_dataset(20261229, 0, 0, "arg")
        path = tmp / "d.jsonl"
        path.write_text(gen.render(meta, notes, cases), encoding="utf-8")
        return path

    def test_tuning_dataset_loads_with_eight_types_of_twenty(self) -> None:
        data = run.load_dataset(TUNING)
        self.assertEqual(len(data["cases"]), 160)
        for t in gen.CASE_TYPES:
            self.assertEqual(sum(1 for c in data["cases"] if c["type"] == t), 20)

    def test_loader_rejects_unknown_record_and_missing_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.jsonl"
            bad.write_text('{"record":"meta","counts":{}}\n{"record":"weird"}\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                run.load_dataset(bad)
            bad.write_text('{"record":"meta"}\n{"record":"case","id":"q1","type":"direct","subtype":"",'
                           '"expected_keys":["nope"],"forbidden_keys":[],"forbidden_text":[],"answer":null,'
                           '"memory_needed":true,"lang":"en","question":"q"}\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                run.load_dataset(bad)

    def test_none_adapter_scores_zero_recall_and_no_false_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = run.load_dataset(self._dataset(Path(tmp)))
            res = run.run_option(adapters.make_adapter("none"), data, 1200)
            self.assertEqual(res["by_type"]["no_memory_needed"]["false_injection_rate"], 0.0)
            self.assertEqual(res["overall"]["injected_rate"], 0.0)

    def test_cli_json_report_and_gate_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_path = self._dataset(Path(tmp))
            # Gate with a fake engine that is the same as fts: multi-hop margin cannot pass.
            from unittest import mock
            fake_mod = type(sys)("whetstone.memory")
            fake_mod.Memory = fake_memory.Memory
            with mock.patch.dict(sys.modules, {"whetstone.memory": fake_mod}):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = run.main(["--dataset", str(data_path), "--options", "fts,graph", "--json", "--gate"])
                report = json.loads(buf.getvalue())
                self.assertEqual(report["cases"], 160)
                self.assertIn("latency_ms", report["options"]["graph"])
                self.assertIn("p99", report["options"]["graph"]["latency_ms"])
                self.assertIn(code, (0, 1))
                self.assertEqual(report["gate"]["pass"], code == 0)
                if code == 1:
                    self.assertTrue(report["gate"]["reasons"])

    def test_cli_gate_without_fts_or_graph_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_path = self._dataset(Path(tmp))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(run.main(["--dataset", str(data_path), "--options", "none", "--gate"]), 1)


class AdapterContractTests(unittest.TestCase):
    def setUp(self) -> None:
        from unittest import mock
        self.fake_mod = type(sys)("whetstone.memory")
        self.fake_mod.Memory = fake_memory.Memory
        self.patch = mock.patch.dict(sys.modules, {"whetstone.memory": self.fake_mod})
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()

    def test_adapter_hides_case_information(self) -> None:
        events = [{"key": "m1", "date": "2026-01-01", "text": "Inês Vidal leads Quartz Lantern.", "sensitivity": "normal"}]
        a = adapters.make_adapter("fts")
        a.reset()
        a.ingest(events)
        self.assertEqual(a._g.add_calls[0]["sensitivity"], "normal")
        self.assertNotIn("expected", json.dumps(a._g.add_calls))
        out = a.query("Quartz Lantern", 1200)
        self.assertEqual(out[0]["key"], "m1")
        a.close()

    def test_graph_adapter_links_co_mentions_from_plain_text(self) -> None:
        events = [
            {"key": "m1", "date": "2026-01-01", "text": "Inês Vidal leads Quartz Lantern.", "sensitivity": "normal"},
            {"key": "m2", "date": "2026-01-02", "text": "Quartz Lantern ships through Tessel Packer.", "sensitivity": "normal"},
        ]
        a = adapters.make_adapter("graph")
        a.reset()
        a.ingest(events)
        self.assertGreaterEqual(a.stats()["links"], 1)
        self.assertEqual(a._g.edges[0][2], "shares_term")
        a.close()

    def test_extract_terms_drops_leading_stopwords_and_folds_accents(self) -> None:
        self.assertEqual(adapters.extract_terms("The Quartz Lantern deadline"), ["quartz lantern"])
        self.assertIn("ines vidal", adapters.extract_terms("Inês Vidal leads Quartz Lantern."))

    def test_unknown_option_is_rejected(self) -> None:
        with self.assertRaises(KeyError):
            adapters.make_adapter("bogus")
        with self.assertRaises(ValueError):
            adapters.MemoryAdapter("hybrid")


if __name__ == "__main__":
    unittest.main()
