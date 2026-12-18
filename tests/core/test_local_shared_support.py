"""Static shared scope checks do not grant access or launch provider work."""

from copy import deepcopy
import hashlib
import unittest
from unittest.mock import patch

import test_batch_support as fixture
from optpilot._experiment_store import database, read_database
from optpilot._local_shared_support import validate_shared_member
from optpilot.definition_store import read_definition


class LocalSharedSupportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.BatchSupportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.evaluation = self.fixture.evaluation
        self.runtime = self.fixture.runtime

    def save(self, document):
        return self.fixture.save(document)

    def check(self, *, role="owner", **changes):
        return validate_shared_member(self.store, self.save(self.evaluation), self.runtime, role=role, **changes)

    def connect(self, config=None):
        original = self.evaluation["spec"]["environments"][""]
        document = deepcopy(read_definition(self.store, original)["document"])
        document["spec"].update(mode="connect", config={"system_id": "system-original"} if config is None else config)
        self.evaluation["spec"]["environments"] = {"": self.save(document)}

    def test_owner_and_peer_supported_is_not_a_readiness_or_connection_claim(self):
        result = self.check()
        self.assertTrue(result["supported"], result)
        self.assertEqual(result["environment"], "")
        self.assertEqual(result["environment_ref"], self.evaluation["spec"]["environments"][""])
        self.connect()
        result = self.check(role="peer")
        self.assertTrue(result["supported"], result)
        self.assertNotIn("ready", result)
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_systems WHERE system_id='system-original'").fetchone()[0], 0)

    def test_static_check_cannot_allocate_execute_or_change_ledger(self):
        ref = self.save(self.evaluation)
        runtime = deepcopy(self.runtime)
        with database(self.store) as keeper:
            keeper.execute("SELECT 1 FROM evaluation_runs").fetchone()

            def hashes():
                return {file.name: hashlib.sha256(file.read_bytes()).hexdigest()
                        for file in self.store.glob("experiments.sqlite3*") if not file.name.endswith("-shm")}

            before = hashes()
            with (patch("subprocess.Popen", side_effect=AssertionError("process started")),
                  patch("socket.socket", side_effect=AssertionError("socket created")),
                  patch("optpilot.definition_resources.freeze_directory", side_effect=AssertionError("resource frozen")),
                  patch("optpilot.evaluation_ledger.allocate_evaluation", side_effect=AssertionError("run allocated"))):
                result = validate_shared_member(self.store, ref, runtime, role="owner")
            self.assertTrue(result["supported"], result)
            self.assertEqual(before, hashes())
        self.assertEqual(runtime, self.runtime)

    def test_role_mode_and_environment_selection_fail_closed(self):
        self.assertFalse(self.check(role="peer")["supported"])
        self.assertFalse(self.check(role="other")["supported"])
        self.assertFalse(self.check(environment="missing")["supported"])
        self.connect()
        self.assertFalse(self.check(role="owner")["supported"])
        self.evaluation["spec"]["environments"]["second"] = self.evaluation["spec"]["environments"][""]
        self.assertFalse(self.check(role="peer", environment="")["supported"])

    def test_peer_config_must_only_identify_a_fixed_system(self):
        original = deepcopy(self.evaluation)
        for config in ({}, {"system_id": ""}, {"system_id": 123}, {"system_id": "x", "initial": {}},
                       {"system_id": "x\0y"}, {"system_id": "系" * 171}):
            with self.subTest(config=config):
                self.evaluation.clear()
                self.evaluation.update(deepcopy(original))
                self.connect(config)
                result = self.check(role="peer")
                self.assertFalse(result["supported"], result)
                self.assertTrue(any("system_id" in issue["message"] for issue in result["support"]["errors"]))

    def test_invalid_runtime_or_missing_ledger_stops_before_support(self):
        ref = self.save(self.evaluation)
        for store, runtime in ((self.store, []), (self.store / "missing", self.runtime)):
            with self.subTest(store=store):
                result = validate_shared_member(store, ref, runtime, role="owner")
                self.assertFalse(result["validation"]["valid"])
                self.assertIsNone(result["support"])
                self.assertFalse(result["supported"])
        self.assertFalse((self.store / "missing").exists())

    def test_shared_budget_rejected_even_if_other_profiles_support_its_meter(self):
        self.evaluation["spec"]["budget"]["limits"] = [
            {"meter": "docker_execution_count", "limit": 7, "enforcement": "hard"}]
        result = self.check()
        self.assertTrue(result["validation"]["valid"], result)
        self.assertFalse(result["supported"])
        self.assertTrue(any("shared usage allocation" in issue["message"] for issue in result["support"]["errors"]))

    def test_background_checks_rejected_including_suite_members(self):
        background = {"prepare": [], "checks": [{"sources": {}, "compute": self.fixture.f.function}], "programs": {}}
        instance = self.fixture.replace_task(self.fixture.f.task_doc, background=background)
        suite = self.save(fixture.fixture.document("TaskSuite", {"name": "shared-suite", "instances": [instance]}))
        self.evaluation["spec"]["instances"] = [suite]
        result = self.check()
        self.assertFalse(result["supported"], result)
        self.assertTrue(any(issue["path"].endswith(".background.checks") for issue in result["support"]["errors"]))

    def test_shared_owner_cannot_use_independent_system_periodic_stop(self):
        task = deepcopy(self.fixture.f.task_doc)
        task["spec"]["stop"] = {"sources": {}, "compute": self.fixture.f.function,
                                  "schedule": {"every": {"clock": "system", "seconds": 1}}}
        self.fixture.replace_task(task)
        result = self.check()
        self.assertTrue(result["validation"]["valid"], result)
        self.assertFalse(result["supported"])
        self.assertTrue(any("coordinated exact checkpoints" in issue["message"] for issue in result["support"]["errors"]))

    def test_program_candidate_requires_only_one_selected_backend(self):
        binding = {"kind": "program", "decisions": ["choose"], "program": self.fixture.f.fixture.program, "options": None}
        self.fixture.replace_task(self.fixture.f.task_doc, binding=binding)
        backend = {"adapter": self.fixture.f.fixture.program, "config": None, "credentials": {}}
        self.runtime["spec"] = {"backends": {"candidate": backend}, "participants": {"participant": {"candidate": "candidate"}}}
        self.assertTrue(self.check()["supported"])
        self.runtime["spec"]["backends"]["tool"] = deepcopy(backend)
        result = self.check()
        self.assertTrue(result["validation"]["valid"], result)
        self.assertFalse(result["supported"])
        self.assertTrue(any("tool Backends" in issue["message"] for issue in result["support"]["errors"]))

    def test_value_candidate_cannot_select_unused_backend(self):
        self.runtime["spec"] = {"backends": {"unused": {
            "adapter": self.fixture.f.fixture.program, "config": None, "credentials": {}}},
            "participants": {"participant": {"candidate": "unused"}}}
        result = self.check()
        self.assertTrue(result["validation"]["valid"], result)
        self.assertFalse(result["supported"])

    def test_environment_backend_is_not_an_approved_callback_deployment(self):
        document = deepcopy(read_definition(self.store, self.evaluation["spec"]["environments"][""])["document"])
        document["spec"]["backends"] = {"simulation": {
            "adapter": self.fixture.f.fixture.program, "config": None, "credentials": {}}}
        self.evaluation["spec"]["environments"] = {"": self.save(document)}
        result = self.check()
        self.assertTrue(result["validation"]["valid"], result)
        self.assertFalse(result["supported"])
        self.assertTrue(any("cannot bind Backends" in issue["message"] for issue in result["support"]["errors"]))

    def test_two_program_participants_cannot_select_distinct_backends(self):
        binding = {"kind": "program", "decisions": ["choose"], "program": self.fixture.f.fixture.program, "options": None}
        instance = self.fixture.replace_task(self.fixture.f.task_doc, binding=binding)
        candidate = self.evaluation["spec"]["participants"]["participant"]
        self.evaluation["spec"]["participants"]["second"] = candidate
        self.evaluation["spec"]["assignments"].append({"participant": "second", "instances": [instance]})
        backend = {"adapter": self.fixture.f.fixture.program, "config": None, "credentials": {}}
        self.runtime["spec"] = {"backends": {"a": backend, "b": deepcopy(backend)}, "participants": {
            "participant": {"candidate": "a"}, "second": {"candidate": "b"}}}
        result = self.check()
        self.assertTrue(result["validation"]["valid"], result)
        self.assertFalse(result["supported"])
        self.assertTrue(any("one Candidate Backend" in issue["message"] for issue in result["support"]["errors"]))

    def test_generator_is_not_admitted_by_shared_profile(self):
        generator = self.save(fixture.fixture.document("CandidateGenerator", {
            "program": self.fixture.f.fixture.program, "options": None}))
        self.evaluation["spec"]["participants"] = {"participant": generator}
        self.evaluation["spec"]["trials"] = {"participant": {"instances": [self.fixture.f.instance],
            "feedback": self.fixture.f.function, "feedback_schema": True}}
        self.runtime["spec"] = {"backends": {"b": {
            "adapter": self.fixture.f.fixture.program, "config": None, "credentials": {}}},
            "participants": {"participant": {"generator": "b"}}}
        result = self.check()
        self.assertTrue(result["validation"]["valid"], result)
        self.assertFalse(result["supported"])
        self.assertTrue(any("direct Candidates" in issue["message"] for issue in result["support"]["errors"]))


if __name__ == "__main__":
    unittest.main()
