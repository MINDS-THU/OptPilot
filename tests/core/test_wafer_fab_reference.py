"""Check the public example against an explicitly supplied, trusted Desktop project."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from catalog.wafer_fab import define as fab
from optpilot.definition_store import (
    definition_dependency_inventory,
    definition_graph_page,
    read_definition,
)
from optpilot.evaluation_queries import evaluation_page


PROJECT = os.environ.get("OPTPILOT_TEST_WAFER_FAB_PROJECT")


@unittest.skipUnless(PROJECT, "Set OPTPILOT_TEST_WAFER_FAB_PROJECT to the trusted Wafer Fab example.")
class WaferFabReferenceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name) / "definitions"

    def test_first_steps_saves_only_the_original_interface(self):
        root = Path(__file__).resolve().parents[2]
        project = Path(PROJECT).resolve()
        result = subprocess.run(
            [sys.executable, "-m", "catalog.wafer_fab.first_steps", str(project)],
            cwd=self.store.parent, text=True, stdout=subprocess.PIPE, check=True,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, [root, root / "src"]))},
        )
        ref = fab.read(project / "study-index.json")["interface"]
        self.assertEqual(result.stdout.splitlines(), [
            ref, "['assign_oht', 'dispatch', 'pair_furnace', 'select_stocker']", "['finished']",
            "on_request", "['choice']",
        ])
        store = self.store.parent / "demo-store"
        self.assertEqual(len(definition_graph_page(store)["definitions"]), 1)
        self.assertEqual(evaluation_page(store)["evaluations"], [])

    def test_maintenance_study_reproduces_eight_saved_versions_without_running(self):
        refs = fab.define(PROJECT, self.store)

        def spec(key, kind):
            return read_definition(self.store, refs[key], expected_kind=kind)["document"]["spec"]

        roots = [refs["evaluation"], refs["control_evaluation"]]
        self.assertEqual(len(definition_graph_page(self.store)["definitions"]), 8)
        inventory = definition_dependency_inventory(self.store, roots)
        self.assertCountEqual(inventory["versions"], refs.values())
        self.assertEqual(evaluation_page(self.store)["evaluations"], [])

        interface = spec("interface", "EnvironmentInterface")
        self.assertEqual(set(interface["operations"]), {
            "dispatch", "assign_oht", "select_stocker", "pair_furnace",
        })
        self.assertEqual(set(interface["events"]), {"finished"})
        environment = spec("environment", "Environment")
        self.assertEqual(environment["environment_interface"], refs["interface"])

        controlled = ["assign_oht", "select_stocker"]
        task = spec("task", "Task")
        self.assertEqual(task["environment_interface"], refs["interface"])
        self.assertCountEqual(task["decisions"], controlled)
        for operation in controlled:
            decision = task["decisions"][operation]
            self.assertEqual(decision["call_mode"], "on_request")
            self.assertEqual(decision["observe"]["schema"],
                             interface["operations"][operation]["request_data_schema"])
        self.assertEqual(task["score"]["sources"]["end"]["name"], "finished")
        self.assertEqual(task["score"]["interpretation"]["objectives"],
                         {"/shift_completed": "maximize", "/last_s": "minimize"})

        instance = spec("instance", "TaskInstance")
        self.assertEqual(instance["task"], refs["task"])
        params = instance["parameters"]
        self.assertEqual(params["initial"]["fleet"], 20)
        self.assertEqual(params["initial"]["controlled"], controlled)
        self.assertEqual(params["horizon_seconds"], 48 * 3600)
        self.assertEqual(params["limits"], {
            "completed": ["min", 360], "hot_completed": ["min", 23], "processed": ["min", 7482],
        })
        self.assertCountEqual(task["score"]["interpretation"]["constraints"],
                              [f"/{key}_residual" for key in params["limits"]])

        for prefix, policy in [("", "oldest"), ("control_", "nearest")]:
            with self.subTest(policy=policy):
                candidate, = spec(prefix + "candidate", "Candidate")["implementations"]
                self.assertEqual(candidate["task"], refs["task"])
                binding = candidate["bindings"]["controller"]
                self.assertEqual(binding["decisions"], controlled)
                self.assertEqual(binding["options"], {"policy": policy, "operations": controlled})
                evaluation = spec(prefix + "evaluation", "Evaluation")
                self.assertEqual(evaluation["environments"], {"simulation": refs["environment"]})
                self.assertEqual(evaluation["instances"], [refs["instance"]])
                self.assertEqual(evaluation["participants"], {"controller": refs[prefix + "candidate"]})
        self.assertEqual(spec("evaluation", "Evaluation")["procedure"],
                         spec("control_evaluation", "Evaluation")["procedure"])

    def test_reports_a_version_mismatch_without_editing_the_project(self):
        read = fab.read

        def mismatched_index(path):
            data = read(path)
            if path.name == "study-index.json":
                data["interface"] = "v-" + "0" * 64
            return data

        with patch.object(fab, "read", mismatched_index):
            with self.assertRaisesRegex(ValueError, "study index for interface"):
                fab.define(PROJECT, self.store)
