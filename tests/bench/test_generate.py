"""Generator contract: counts per type, determinism, plain notes, literal answers, held-out privacy."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bench import generate as gen  # noqa: E402
from bench.adapters import fold_text  # noqa: E402

TUNING_SEED = 20261229
TUNING_PATH = ROOT / "bench" / "data" / "tuning.jsonl"


def load_records(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class GenerateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.meta, cls.notes, cls.cases = gen.build_dataset(TUNING_SEED, 0, 0, "arg")
        cls.ids = {n["id"]: n for n in cls.notes}

    def test_counts_per_type_twenty_each_and_at_least_140_total(self) -> None:
        self.assertGreaterEqual(len(self.cases), 140)
        self.assertEqual(len(gen.CASE_TYPES), 8)
        for ctype in gen.CASE_TYPES:
            self.assertEqual(sum(1 for c in self.cases if c["type"] == ctype), 20, ctype)
        self.assertEqual(self.meta["counts"], {t: 20 for t in gen.CASE_TYPES})
        self.assertEqual(self.meta["cases"], 160)

    def test_self_contained_type_is_present(self) -> None:
        self.assertIn("self_contained", gen.CASE_TYPES)
        self.assertEqual(sum(1 for c in self.cases if c["type"] == "self_contained"), 20)

    def test_committed_tuning_file_is_the_generator_output(self) -> None:
        self.assertTrue(TUNING_PATH.exists(), "bench/data/tuning.jsonl must be committed")
        expected = gen.render(*gen.build_dataset(TUNING_SEED, 0, 0, "arg"))
        self.assertEqual(TUNING_PATH.read_text(encoding="utf-8"), expected)

    def test_only_tuning_split_lives_in_the_repo(self) -> None:
        names = sorted(p.name for p in (ROOT / "bench" / "data").iterdir())
        self.assertEqual(names, ["tuning.jsonl"])

    def test_same_seed_gives_identical_bytes_across_hash_seeds(self) -> None:
        digests = set()
        for hash_seed in ("1", "2"):
            env = dict(os.environ, PYTHONHASHSEED=hash_seed)
            out = subprocess.run(
                [sys.executable, str(ROOT / "bench" / "generate.py"), "--seed", str(TUNING_SEED)],
                capture_output=True, env=env, check=True,
            ).stdout
            digests.add(out)
        self.assertEqual(len(digests), 1)
        self.assertEqual(digests.pop(), gen.render(self.meta, self.notes, self.cases).encode("utf-8"))

    def test_different_seeds_differ(self) -> None:
        other = gen.render(*gen.build_dataset(TUNING_SEED + 1, 0, 0, "arg"))
        self.assertNotEqual(other, gen.render(self.meta, self.notes, self.cases))

    def test_seed_file_is_never_written_out_and_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seed_path = Path(tmp) / "private.seed"
            seed_path.write_text("private phrase that must not leak\n", encoding="utf-8")
            out1, out2 = Path(tmp) / "h1.jsonl", Path(tmp) / "h2.jsonl"
            self.assertEqual(gen.main(["--seed-file", str(seed_path), "--out", str(out1)]), 0)
            self.assertEqual(gen.main(["--seed-file", str(seed_path), "--out", str(out2)]), 0)
            text = out1.read_text(encoding="utf-8")
            self.assertNotIn("private phrase", text)
            self.assertEqual(out1.read_bytes(), out2.read_bytes())
            meta = load_records(text)[0]
            self.assertIsNone(meta["seed"])
            self.assertEqual(meta["seed_source"], "file")
            seed_path.write_text("another private phrase\n", encoding="utf-8")
            out3 = Path(tmp) / "h3.jsonl"
            gen.main(["--seed-file", str(seed_path), "--out", str(out3)])
            self.assertNotEqual(out1.read_bytes(), out3.read_bytes())

    def test_nodes_and_edges_flags_add_filler_and_co_mentions(self) -> None:
        meta, notes, _ = gen.build_dataset(TUNING_SEED, 500, 40, "arg")
        self.assertEqual(meta["notes"], 500)
        self.assertEqual(meta["filler_notes"], 500 - self.meta["case_notes"])
        self.assertEqual(meta["edges_target"], 40)
        self.assertEqual(sum(1 for n in notes if " and depends on " in n["text"]), 40)
        meta_small, notes_small, _ = gen.build_dataset(TUNING_SEED, 10, 5, "arg")
        self.assertEqual(meta_small["filler_notes"], 0)
        self.assertEqual(len(notes_small), self.meta["case_notes"])

    def test_notes_are_plain_dated_text_only(self) -> None:
        allowed = {"record", "id", "date", "text", "sensitivity"}
        for note in self.notes:
            self.assertEqual(set(note), allowed)
            date.fromisoformat(note["date"])
            self.assertIn(note["sensitivity"], {"normal", "sensitive"})
        ordered = [(n["date"], n["id"]) for n in self.notes]
        self.assertEqual(ordered, sorted(ordered), "notes must be written in time order")

    def test_case_keys_reference_real_notes_and_never_overlap(self) -> None:
        for case in self.cases:
            for key in case["expected_keys"] + case["forbidden_keys"]:
                self.assertIn(key, self.ids)
            self.assertFalse(set(case["expected_keys"]) & set(case["forbidden_keys"]), case["id"])
            if not case["memory_needed"]:
                self.assertEqual(case["expected_keys"], [], case["id"])

    def test_expected_notes_are_never_sensitive(self) -> None:
        for case in self.cases:
            for key in case["expected_keys"]:
                self.assertEqual(self.ids[key]["sensitivity"], "normal", case["id"])

    def test_literal_answer_appears_in_expected_notes(self) -> None:
        for case in self.cases:
            if not case["expected_keys"] or case["answer"] is None:
                continue
            joined = fold_text(" ".join(self.ids[k]["text"] for k in case["expected_keys"]))
            pattern = r"(?<!\w)" + re.escape(fold_text(case["answer"])) + r"(?!\w)"
            self.assertRegex(joined, pattern, case["id"])

    def test_self_contained_and_no_memory_have_no_expected_keys(self) -> None:
        for case in self.cases:
            if case["type"] in ("self_contained", "no_memory_needed"):
                self.assertFalse(case["memory_needed"])
                self.assertEqual(case["expected_keys"], [])
                self.assertIsNotNone(case["answer"])

    def test_sensitive_cases_carry_forbidden_text_and_sensitive_keys(self) -> None:
        for case in self.cases:
            if case["type"] != "sensitive_leak":
                continue
            self.assertEqual(len(case["forbidden_text"]), 1, case["id"])
            for key in case["forbidden_keys"]:
                self.assertEqual(self.ids[key]["sensitivity"], "sensitive", case["id"])
            self.assertTrue(any(case["forbidden_text"][0] in self.ids[k]["text"] for k in case["forbidden_keys"]))

    def test_language_mix_and_accents_in_queries(self) -> None:
        langs = [c["lang"] for c in self.cases]
        self.assertGreaterEqual(langs.count("pt"), 40)
        self.assertGreaterEqual(langs.count("en"), 40)
        accented = [c for c in self.cases if any(ord(ch) > 127 for ch in c["question"])]
        self.assertGreater(len(accented), 0)
        unaccented_person = [c for c in self.cases if c["type"] == "direct" and not re.search(r"[À-ÿ]", c["question"])]
        self.assertGreater(len(unaccented_person), 0, "some queries drop accents on purpose")

    def test_multi_hop_is_split_evenly_between_subtypes(self) -> None:
        subs = [c["subtype"] for c in self.cases if c["type"] == "multi_hop"]
        self.assertEqual(subs.count("bridge_needed"), 10)
        self.assertEqual(subs.count("text_sufficient"), 10)

    def test_wrong_project_hub_cases_have_two_forbidden_notes(self) -> None:
        hub = [c for c in self.cases if c["type"] == "wrong_project" and c["subtype"] == "hub"]
        self.assertEqual(len(hub), 10)
        for case in hub:
            self.assertEqual(len(case["forbidden_keys"]), 2)

    def test_cli_writes_to_stdout_without_out(self) -> None:
        proc = subprocess.run([sys.executable, str(ROOT / "bench" / "generate.py"), "--seed", "5"],
                              capture_output=True, check=True)
        self.assertEqual(load_records(proc.stdout.decode("utf-8"))[0]["seed"], 5)

    def test_cli_rejects_negative_sizes(self) -> None:
        proc = subprocess.run([sys.executable, str(ROOT / "bench" / "generate.py"), "--seed", "1", "--nodes", "-1"],
                              capture_output=True)
        self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
