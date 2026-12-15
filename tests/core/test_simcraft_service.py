"""Independent factory ownership, recovery and cross-system isolation."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from optpilot._simcraft_callback import SimCraftCallback
from optpilot.simcraft_service import _Factory, _private
from test_simcraft_runner import queue


ROOT = Path(__file__).resolve().parents[2]
SDK = os.environ.get("OPTPILOT_TEST_SIMCRAFT_PYTHON")


class FactoryBindingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.model = SimCraftCallback(queue())
        self.addCleanup(self.model.close)
        self.spec = {"endpoint": {"service_id": "service"}, "environment": "environment",
                     "runtime_source": {"ref": "fixed"}, "program": {"command": ["python", "relay.py"]},
                     "interpreter": {"version": "test"}}
        contract = self.model.contract.document
        self.bind = {"endpoint": self.spec["endpoint"], "options": {
            "deployment": {"environment_version": "environment", **{
                k: self.spec[k] for k in ("runtime_source", "program", "interpreter")}},
            "coordinator_id": "first", "interface": contract["interface"]["spec"],
            "initialization_schema": contract["initial_schema"], "config": {},
        }}

    def connection(self):
        return _Factory(self.root, self.spec, self.model).connection()

    def test_refuse_other_endpoints_programs_and_invocations_before_attachment(self):
        handle = self.connection()
        with self.assertRaisesRegex(ValueError, "verified"):
            handle("dispatch", {})
        for field, update in (("endpoint", {"service_id": "other"}), ("options", {"config": {"unknown": 1}})):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "bindings"):
                handle("bootstrap", {**self.bind, field: {**self.bind[field], **update}})
        changed = deepcopy(self.bind)
        changed["options"]["deployment"]["program"]["command"] = ["python", "changed.py"]
        with self.assertRaisesRegex(ValueError, "bindings"):
            handle("bootstrap", changed)
        self.assertFalse((self.root / "provider").exists())

    def test_owner_and_provider_identity_survive_process_restart(self):
        owner = self.connection()("bootstrap", self.bind)
        self.assertEqual(owner, self.connection()("bootstrap", self.bind))
        changed = deepcopy(self.bind)
        changed["options"]["coordinator_id"] = "second"
        with self.assertRaisesRegex(ValueError, "owner"):
            self.connection()("bootstrap", changed)
        self.assertEqual(owner, self.connection()("bootstrap", self.bind))

    def test_missing_journal_or_owner_never_resets_an_existing_system(self):
        self.connection()("bootstrap", self.bind)
        journal = self.root / "provider" / "requests.sqlite3"
        journal.rename(self.root / "saved.sqlite3")
        with self.assertRaisesRegex(ValueError, "journals"):
            self.connection()("bootstrap", self.bind)
        self.assertFalse(journal.exists())
        (self.root / "owner.json").rename(self.root / "saved.json")
        with self.assertRaisesRegex(ValueError, "adopt"):
            self.connection()("bootstrap", self.bind)

    @unittest.skipUnless(os.name == "posix", "The factory requires private POSIX directories.")
    def test_nonprivate_roots_and_symlinks_are_rejected(self):
        forbidden = self.root / "public"
        forbidden.mkdir()
        forbidden.chmod(0o755)
        link = self.root / "alias"
        link.symlink_to(self.root)
        for path in (forbidden, link):
            with self.assertRaisesRegex(ValueError, "private"):
                _private(path)


@unittest.skipUnless(SDK and os.name == "posix" and os.environ.get("OPTPILOT_TEST_SIMCRAFT_SERVICE"),
                     "Opt in to the SimCraft SDK and private Unix socket tests.")
class ExternalSimCraftFactoryTests(unittest.TestCase):
    def test_four_systems_and_recovery_across_both_process_boundaries(self):
        result = subprocess.check_output([SDK, "-m", "catalog.simcraft_dispatch.factory"], cwd=ROOT, timeout=90,
                                         env={**os.environ, "PYTHONPATH": str(ROOT / "src"),
                                              "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(json.loads(result), {
            "systems": 4, "clocks": [120, 10, 60, 70], "events": 4, "connected_at": 60,
            "relay_recovery": 10, "service_recovery": 60, "reset_clock": 0,
            "wrong_system": "request_closed", "old_control": "reply_permission_revoked",
        })
