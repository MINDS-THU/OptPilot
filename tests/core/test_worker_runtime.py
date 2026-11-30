"""Observed runtime receipts survive failures without collecting host secrets."""
import json
import hashlib
import copy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from optpilot import experiment
from optpilot._runtime_receipt import attach, capture, validate
from optpilot._worker_process import run_process


class WorkerRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.store = self.directory / "records"
        environment = patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(self.directory / "resources"),
                                              "EXAMPLE_SECRET": "runtime-secret-must-not-leak",
                                              "PIP_INDEX_URL": "https://user:credential@private.invalid"})
        environment.start()
        self.addCleanup(environment.stop)

    def project(self, code, **selection):
        root = self.directory / "project"
        root.mkdir()
        (root / "grade.py").write_text(code)
        manifest = {"tasks": [{"id": "task", "evaluator": "grade.py:grade", "metrics": ["score"],
                               "decisionContract": {"format": "parameters"}}],
                    "instances": [{"id": "case", "task": "task"}],
                    "candidates": [{"id": "candidate", "format": "parameters", "value": {}}]}
        (root / "optpilot.experiment.yaml").write_text(json.dumps(manifest))
        return experiment.review(root, self.store, {"instanceIds": ["case"], "candidateIds": ["candidate"], **selection})

    def test_success_receipt_is_observed_in_isolated_worker_and_retained(self):
        review = self.project("def grade(candidate, context): return {'score': 1}\n")
        result = experiment.execute(self.store, review["id"], "observed")
        self.assertEqual(result["state"], "succeeded", result.get("error"))
        receipt = result["trials"][0]["attempts"][0]["runtimeReceipt"]
        validate(receipt, origin="local-python")
        self.assertTrue(receipt["environment"]["isolated"])
        self.assertEqual(receipt["python"]["version"], ".".join(map(str, sys.version_info[:3])))
        self.assertEqual(len(receipt["core"]["workerSha256"]), 64)
        serialized = json.dumps(receipt)
        for private in ("runtime-secret-must-not-leak", "credential", "PIP_INDEX_URL", str(Path.home()), sys.executable):
            self.assertNotIn(private, serialized)
        self.assertEqual(experiment.execute(self.store, review["id"], "observed"), result)

    def test_timeout_keeps_receipt_and_bounded_noisy_logs(self):
        review = self.project("import os,time\ndef grade(c,ctx):\n"
                              " for _ in range(1024): os.write(2,b'noisy-log'*1024)\n"
                              " time.sleep(20)\n", timeoutSeconds=1)
        result = experiment.execute(self.store, review["id"], "timeout")
        self.assertEqual(result["state"], "failed")
        attempt = result["trials"][0]["attempts"][0]
        validate(attempt["runtimeReceipt"], origin="local-python")
        self.assertLess(len(attempt["logs"]), 16500)
        self.assertIn("earlier log bytes omitted", attempt["logs"])
        self.assertIn("exceeded", attempt["error"])

    def test_bad_result_keeps_runtime_before_failure(self):
        review = self.project("import os\ndef grade(c,ctx):\n os.write(1,b'invalid-frame\\n')\n return {'score': 1}\n")
        result = experiment.execute(self.store, review["id"], "bad-result")
        self.assertEqual(result["state"], "failed")
        validate(result["trials"][0]["attempts"][0]["runtimeReceipt"], origin="local-python")

    def test_receipt_identity_cannot_change_on_retry_of_same_attempt(self):
        worker = Path(__file__)
        receipt = capture(origin="ssh-python", core_version="0.2.0", role="evaluate", worker_path=worker)
        record = {}
        attach(record, receipt, origin="ssh-python")
        attach(record, receipt, origin="ssh-python")
        changed = capture(origin="ssh-python", core_version="0.3.0", role="evaluate", worker_path=worker)
        with self.assertRaisesRegex(ValueError, "changed"):
            attach(record, changed, origin="ssh-python")
        with self.assertRaisesRegex(ValueError, "origin"):
            attach({}, receipt, origin="local-python")

    def test_distribution_metadata_is_bounded_and_excludes_urls(self):
        class Distribution:
            metadata = {"Name": "example-package", "Direct-URL": "https://private.invalid/secret"}
            version = "1!2.0"
        with patch("optpilot._runtime_receipt.metadata.distributions", return_value=iter([Distribution()] * 1000)):
            receipt = capture(origin="local-python", core_version="0.2.0", role="evaluate", worker_path=Path(__file__))
        self.assertTrue(receipt["dependencies"]["incomplete"])
        self.assertEqual(receipt["dependencies"]["versions"], {"example-package": "1!2.0"})
        self.assertNotIn("private.invalid", json.dumps(receipt))

    def test_forged_receipts_with_nested_secrets_are_rejected_even_with_correct_hash(self):
        original = capture(origin="local-python", core_version="0.2.0", role="evaluate", worker_path=Path(__file__))
        mutations = (
            lambda value: value["environment"].update(API_TOKEN="do-not-export"),
            lambda value: value["core"].update(executable="/private/user/python"),
            lambda value: value["dependencies"].update(direct_url="https://user:password@private.invalid"),
            lambda value: value["dependencies"]["versions"].update({"package": "https://user:password@private.invalid"}),
            lambda value: value["environment"].update(virtualenv="do-not-export"),
            lambda value: value.update(role="unrecognized"),
            lambda value: value.update(capturedAt="not-a-date"),
        )
        for mutate in mutations:
            receipt = copy.deepcopy(original)
            mutate(receipt)
            receipt.pop("id")
            receipt["id"] = "runtime:sha256:" + hashlib.sha256(json.dumps(
                receipt, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
            with self.subTest(receipt=receipt), self.assertRaises(ValueError):
                validate(receipt)

    @unittest.skipUnless(os.name == "posix", "The SSH supervisor supports POSIX remote hosts")
    def test_uploaded_ssh_worker_bounds_logs_and_captures_the_remote_receipt(self):
        from optpilot.experiment_ssh import _bundle
        from optpilot._ssh_trial_worker import unpack, write_json
        grader = self.directory / "grader"
        grader.mkdir()
        (grader / "grade.py").write_text(
            "import os\ndef grade(c,ctx):\n"
            " for _ in range(1024): os.write(2,b'noisy-remote'*1024)\n"
            " return {'score': 6}\n")
        job = self.directory / "remote-job"
        job.mkdir()
        payload = {"entrypoint": "grade.py:grade", "candidate": {"format": "parameters", "value": {}}, "context": {}}
        unpack(_bundle(payload, grader, None, 10), job)
        write_json(job / "state.json", {"state": "queued"})
        process = run_process([sys.executable, "-I", str(job / "driver.py"), "supervise", str(job)], timeout=15)
        self.assertEqual(process.returncode, 0, process.logs)
        result = json.loads((job / "state.json").read_text())
        self.assertEqual(result["state"], "succeeded", result)
        self.assertEqual(result["value"], {"score": 6})
        validate(result["runtimeReceipt"], origin="ssh-python")
        self.assertLess(len(result["logs"]), 16500)
        self.assertIn("earlier log bytes omitted", result["logs"])
        self.assertFalse((job / "err").exists(), "Remote stderr must not grow an unbounded disk log")
        self.assertFalse((job / "out").exists())

    @unittest.skipUnless(os.name == "posix", "The SSH supervisor supports POSIX remote hosts")
    def test_remote_timeout_preserves_receipt_and_stops_inherited_pipe_descendant(self):
        from optpilot.experiment_ssh import _bundle
        from optpilot._ssh_trial_worker import unpack, write_json
        import time

        grader = self.directory / "grader"
        grader.mkdir()
        heartbeat = self.directory / "remote-heartbeat"
        child = ("import time\nfrom pathlib import Path\np=Path(" + repr(str(heartbeat)) + ")\n"
                 "while True:\n p.write_text(str(time.monotonic()))\n time.sleep(.02)\n")
        (grader / "grade.py").write_text(
            "import subprocess,sys,time\ndef grade(c,ctx):\n"
            " subprocess.Popen([sys.executable,'-u','-c'," + repr(child) + "])\n time.sleep(20)\n")
        job = self.directory / "remote-job"
        job.mkdir()
        payload = {"entrypoint": "grade.py:grade", "candidate": {"format": "parameters", "value": {}}, "context": {}}
        unpack(_bundle(payload, grader, None, 1), job)
        write_json(job / "state.json", {"state": "queued"})
        process = run_process([sys.executable, "-I", str(job / "driver.py"), "supervise", str(job)], timeout=10)
        self.assertEqual(process.returncode, 0, process.logs)
        result = json.loads((job / "state.json").read_text())
        self.assertEqual(result["state"], "failed", result)
        self.assertIn("exceeded", result["error"])
        validate(result["runtimeReceipt"], origin="ssh-python")
        self.assertTrue(heartbeat.exists())
        before = heartbeat.read_text()
        time.sleep(.1)
        self.assertEqual(heartbeat.read_text(), before)


if __name__ == "__main__":
    unittest.main()
