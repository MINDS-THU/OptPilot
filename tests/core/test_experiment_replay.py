"""Recorded trials replay their immutable trace through the saved viewer."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from optpilot import experiment
from optpilot._experiment_interface import launch_options, prepare_launch
from optpilot._experiment_store import database, transaction


class ExperimentReplayTest(unittest.TestCase):
    def test_recorded_trace_is_immutable_and_uses_only_the_saved_viewer(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = root / "ledger"
            source = root / "project"
            source.mkdir()
            (source / "optpilot.experiment.yaml").write_text(json.dumps({
                "environments": [{
                    "id": "grid", "files": ["private.txt"],
                    "interface": {"entrypoint": "viewer.py", "replayFormat": "test-telemetry.v1"},
                }],
                "tasks": [{
                    "id": "task", "environment": "grid", "evaluator": "grade.py:evaluate",
                    "metrics": ["score"], "decisionContract": {"format": "program"},
                }],
                "instances": [{"id": "case", "task": "task"}],
                "candidates": [{"id": "baseline", "format": "program", "entrypoint": "candidate.py:decide"}],
            }), encoding="utf-8")
            (source / "grade.py").write_text(
                "def evaluate(candidate, context):\n"
                "    result = candidate()\n"
                "    outcome = {'metrics': {'score': result['score']}}\n"
                "    if 'replay' in result:\n"
                "        outcome['replay'] = result['replay']\n"
                "    return outcome\n",
                encoding="utf-8",
            )
            (source / "private.txt").write_text("grader only", encoding="utf-8")
            (source / "viewer.py").write_text("# saved viewer\n", encoding="utf-8")
            trace = {"events": [{"t": 3, "x": 8}]}

            def run(name, result):
                (source / "candidate.py").write_text(f"def decide(): return {result!r}\n", encoding="utf-8")
                plan = experiment.review(source, store, {"instanceIds": ["case"], "candidateIds": ["baseline"]})
                result = experiment.execute(store, plan["id"], name)
                return result["trials"][0]

            unrecorded = run("old", {"score": 4})
            old = {"kind": "run", "id": "old", "trialId": unrecorded["id"]}
            self.assertNotIn("replay", unrecorded)
            self.assertFalse(launch_options(store, old)["replay"])
            self.assertEqual(launch_options(store, dict(old, mode="replay"))["availability"], "unavailable")

            invalid = run("malformed", {"score": 8, "replay": {"format": "other.v1", "data": trace}})
            self.assertEqual(invalid["state"], "failed")
            self.assertIn("declared format", invalid["error"])
            self.assertNotIn("replay", invalid)

            saved = run("new", {"score": 8, "replay": {"format": "test-telemetry.v1", "data": trace}})
            chosen = {"kind": "run", "id": "new", "trialId": saved["id"], "mode": "replay"}
            self.assertTrue(saved["replay"])
            self.assertTrue(launch_options(store, chosen)["replay"])
            self.assertNotIn("replay", saved["attempts"][0])
            (source / "viewer.py").write_text("raise RuntimeError('current viewer')\n", encoding="utf-8")
            (source / "candidate.py").write_text("raise RuntimeError('current candidate')\n", encoding="utf-8")
            destination = root / "replay"
            launch = prepare_launch(store, chosen, destination)
            context = json.loads(Path(launch["contextFile"]).read_text(encoding="utf-8"))
            self.assertEqual(launch["mode"], "replay")
            self.assertEqual(context["traceFormat"], "test-telemetry.v1")
            self.assertEqual(context["seed"], saved["seed"])
            self.assertEqual(context["candidateId"], saved["candidateVersionId"])
            self.assertEqual(json.loads(Path(context["traceFile"]).read_text(encoding="utf-8")), trace)
            self.assertEqual((destination / "environment/viewer.py").read_text(encoding="utf-8"), "# saved viewer\n")
            self.assertFalse((destination / "environment/private.txt").exists())
            self.assertFalse((destination / "candidate").exists())
            self.assertEqual(experiment.detail(store, "new")["trials"][0], saved)
            with self.assertRaisesRegex(ValueError, "original evaluation and trial identifiers"):
                prepare_launch(store, dict(chosen, seed=42), root / "override")
            with database(store) as db, transaction(db):
                db.execute("UPDATE trial_replays SET bytes=? WHERE trial=?", (b"{}", saved["id"]))
            with self.assertRaisesRegex(ValueError, "integrity check"):
                prepare_launch(store, chosen, root / "damaged")


if __name__ == "__main__":
    unittest.main()
