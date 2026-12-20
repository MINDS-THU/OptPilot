"""Queue definition tests and opt-in qualification with the SimCraft SDK."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from optpilot._experiment_store import database
from optpilot.definition_resources import read_directory
from optpilot.definition_store import definition_dependency_inventory, definition_graph_page, read_definition
from optpilot.evaluation_queries import evaluation_page
from optpilot.simcraft import describe


EXAMPLE = Path(__file__).resolve().parents[2] / "catalog" / "simcraft_queue"
SDK_PYTHON = os.environ.get("OPTPILOT_TEST_SIMCRAFT_PYTHON")
SDK_IMAGE = os.environ.get("OPTPILOT_TEST_SIMCRAFT_IMAGE")


class SimCraftQueueReferenceTests(unittest.TestCase):
    def test_reference_contract_and_release_pin_without_optional_sdk(self):
        declarations = SimpleNamespace(**runpy.run_path(str(EXAMPLE / "simulation" / "model.py")))
        worker = runpy.run_path(str(EXAMPLE / "simulation" / "worker.py"))
        provenance = json.loads((EXAMPLE / "provenance.json").read_text(encoding="utf-8"))["upstream"]
        self.assertEqual(provenance["distribution"], "simcraft-worlds")
        self.assertEqual(provenance["import"], "simcraft_worlds")
        self.assertEqual(provenance["version"], worker["VERSION"])
        self.assertEqual(provenance["revision"], worker["REVISION"])
        self.assertEqual(provenance["package_sha256"], worker["SDK_SHA256"])
        self.assertEqual(provenance["wheel_sha256"],
                         "3fa76a11d22a5d54c01229a890ecb874f61147650bf164daf37c49a6db57c896")
        contract = describe(declarations)
        self.assertEqual(contract["interface"]["kind"], "EnvironmentInterface")
        self.assertEqual(contract["binding"]["gateway"], "choose_capacity")
        self.assertEqual(set(contract["interface"]["spec"]["events"]), {"queue_tick"})

    def test_define_command_registers_a_shared_queue_without_running_it(self):
        from catalog.simcraft_queue.simulation import model

        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory) / "queue-definitions"
            result = subprocess.run(
                [sys.executable, "-m", "catalog.simcraft_queue.define", store], cwd=EXAMPLE.parents[1],
                capture_output=True, text=True, timeout=30, check=True,
            )
            refs = json.loads(result.stdout)
            self.assertEqual(set(refs), {"early", "late"})
            early, late = refs["early"], refs["late"]
            for key in ("interface", "environment", "task", "instance"):
                self.assertEqual(early[key], late[key])
            for key in ("candidate", "evaluation"):
                self.assertNotEqual(early[key], late[key])

            nodes = definition_graph_page(store)["definitions"]
            inventory = definition_dependency_inventory(store, [early["evaluation"], late["evaluation"]])
            self.assertEqual(len(nodes), 8)
            self.assertCountEqual(inventory["versions"], [node["ref"] for node in nodes])
            self.assertEqual(evaluation_page(store)["evaluations"], [])

            def spec(ref, kind):
                return read_definition(store, ref, expected_kind=kind)["document"]["spec"]

            interface = spec(early["interface"], "EnvironmentInterface")
            self.assertEqual(interface, describe(model)["interface"]["spec"])
            env = spec(early["environment"], "Environment")
            self.assertEqual(env["environment_interface"], early["interface"])
            task = spec(early["task"], "Task")
            self.assertEqual(task["environment_interface"], early["interface"])
            self.assertEqual(task["parameters"], model.INITIAL_SCHEMA)
            self.assertEqual(task["decisions"]["capacity"]["operations"], ["choose_capacity"])
            self.assertEqual(task["score"]["sources"]["latest"]["name"], "queue_tick")
            self.assertEqual(task["score"]["interpretation"]["objectives"],
                             {"/completed": "maximize", "/waiting": "minimize"})
            instance = spec(early["instance"], "TaskInstance")
            self.assertEqual(instance["task"], early["task"])
            self.assertEqual(instance["parameters"], model.INITIAL)
            for plan, capacities in ((early, [2, 2, 1, 1]), (late, [1, 1, 2, 2])):
                candidate, = spec(plan["candidate"], "Candidate")["implementations"]
                self.assertEqual(candidate["task"], plan["task"])
                self.assertEqual(candidate["bindings"]["controller"]["options"]["capacities"], capacities)
                evaluation = spec(plan["evaluation"], "Evaluation")
                self.assertEqual(evaluation["environments"], {"queue": plan["environment"]})
                self.assertEqual(evaluation["instances"], [plan["instance"]])
                self.assertEqual(evaluation["participants"], {"controller": plan["candidate"]})

            directories = [r for r in inventory["resources"] if r["class"] == "Directory"]
            self.assertCountEqual(
                [[e["path"] for e in read_directory(store, ref)["entries"]] for ref in directories],
                [["interactive.py", "model.py", "worker.py"], ["controller.py", "functions.py", "procedure.py"]],
            )

    def test_changing_one_schedule_only_versions_its_candidate_and_evaluation(self):
        from catalog.simcraft_queue.define import define, register_plans, schedules

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(sys.modules, {"simcraft_worlds": None}),
            patch("subprocess.Popen", side_effect=AssertionError("Authoring must not start programs")),
        ):
            store = Path(directory) / "definitions"
            first = define(store, EXAMPLE)
            self.assertEqual(define(store, EXAMPLE), first)
            plans = schedules()
            plans["late"] = [1, 2, 1, 2]
            late = first["late"]
            updated = register_plans(store, EXAMPLE, late["interface"], late["environment"], plans)
            self.assertEqual(updated["early"], first["early"])
            changed = {key for key in late if updated["late"][key] != late[key]}
            self.assertEqual(changed, {"candidate", "evaluation"})
            self.assertEqual(len(definition_graph_page(store)["definitions"]), 10)
            original = read_definition(store, late["evaluation"])["document"]["spec"]
            self.assertEqual(original["participants"], {"controller": late["candidate"]})

    def test_comparison_rejects_unequal_budgets_and_unapproved_execution(self):
        from catalog.simcraft_queue.compare import compare

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "queue"
            plans = {"early": [2, 2, 1, 1], "late": [1, 1, 2, 2]}
            for schedule in ([1, 1, 1, 2], [1, 1, 2], [True, 1, 2, 2], [2, 2, 1, 1], [0, 2, 2, 2]):
                with self.subTest(schedule=schedule), self.assertRaises(ValueError):
                    compare(root, {**plans, "late": schedule})
            with self.assertRaisesRegex(ValueError, "schedule names"):
                compare(root, {"early": plans["early"], "../late": plans["late"]})
            with self.assertRaisesRegex(ValueError, "execute=True"):
                compare(root, plans, image="sha256:" + "0" * 64)
            with self.assertRaisesRegex(ValueError, "execute=True"):
                compare(root, plans, execute=True)
            self.assertFalse(root.exists())
            root.mkdir()
            with self.assertRaises(FileExistsError):
                compare(root, plans)

    @unittest.skipUnless(SDK_PYTHON, "Set OPTPILOT_TEST_SIMCRAFT_PYTHON to the pinned SDK interpreter.")
    def test_compare_schedules_on_one_fixed_instance(self):
        self.check_comparison("preview")

    @unittest.skipUnless(SDK_PYTHON and SDK_IMAGE and os.name == "posix", "Set the SDK interpreter and Docker image.")
    def test_queue_evaluations_record_two_independent_measurements(self):
        self.check_comparison("evaluation", "--execute", "--image", SDK_IMAGE)

    def check_comparison(self, mode, *args):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "queue"
            result = subprocess.run(
                [SDK_PYTHON, "-m", "catalog.simcraft_queue.compare", root, *args], cwd=EXAMPLE.parents[1],
                env={**os.environ, "PYTHONPATH": str(EXAMPLE.parents[1] / "src")},
                capture_output=True, text=True, timeout=1200 if args else 30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = json.loads((root / "comparison.json").read_text(encoding="utf-8"))
            self.assertEqual(rows, json.loads(result.stdout))
            self.assertEqual(set(rows), {"early", "late"})
            evaluations = []
            for name, backlog in (("early", [4, 2, 1, 0]), ("late", [5, 4, 2, 0])):
                row = rows[name]
                self.assertEqual(row["mode"], mode)
                self.assertEqual(row["backlog"], backlog)
                self.assertEqual(row["metrics"], {"completed": 6, "backlog": 0, "waiting": sum(backlog)})
                evaluations.append(read_definition(root / "ledger", row["evaluation"])["document"]["spec"])
            early, late = evaluations
            self.assertEqual(early["environments"], late["environments"])
            self.assertEqual(early["instances"], late["instances"])
            self.assertNotEqual(early["participants"], late["participants"])
            with database(root / "ledger") as db:
                counts = db.execute("SELECT COUNT(*), COUNT(sealed_at) FROM evaluation_runs").fetchone()
                self.assertEqual(tuple(counts), (2, 2) if args else (0, 0))

    def scaffold(self, root, *args):
        subprocess.run([sys.executable, EXAMPLE / "run.py", "scaffold", root, *args], check=True, timeout=30)

    @unittest.skipUnless(SDK_PYTHON, "Set OPTPILOT_TEST_SIMCRAFT_PYTHON to the pinned SDK interpreter.")
    def test_headless_simcraft_project(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.scaffold(root)
            command = [SDK_PYTHON, root / "simulation" / "worker.py"]
            result = subprocess.run([*command, "--capabilities"], check=True, capture_output=True, text=True, timeout=20)
            capabilities = json.loads(result.stdout)
            self.assertEqual(capabilities["revision"], "pypi:simcraft-worlds@0.2.0a1")
            provenance = json.loads((root / "dependencies" / "simcraft-reference.json").read_text())["upstream"]
            self.assertEqual(capabilities["distribution"], provenance["version"])
            self.assertEqual(capabilities["sdk_sha256"], provenance["package_sha256"])
            self.assertEqual(capabilities["capabilities"]["extensions"], {})
            for capacity, expected in ((1, {"completed": 4, "backlog": 2, "waiting": 14}),
                                       (2, {"completed": 6, "backlog": 0, "waiting": 6})):
                payload = {"initial": {"arrivals": 6, "ticks": 4}, "arguments": {"capacity": capacity}}
                result = subprocess.run(command, input=json.dumps(payload), check=True, capture_output=True, text=True, timeout=20)
                self.assertEqual(json.loads(result.stdout), expected)
            invalid = {"initial": {"arrivals": 6, "ticks": 4}, "arguments": {"capacity": True}}
            result = subprocess.run(command, input=json.dumps(invalid), capture_output=True, text=True, timeout=20)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Expected capacity 1 or 2", result.stderr)
            result = subprocess.run([SDK_PYTHON, "-c",
                "import sys; from simcraft_worlds.workbench.project_runner import run_project; "
                "value=run_project(sys.argv[1]); print(__import__('json').dumps(value))", root / "simulation"],
                check=True, capture_output=True, text=True, timeout=20)
            project = json.loads(result.stdout)
            self.assertEqual(project["status"], "completed")
            self.assertEqual(project["frames"], 5)
            self.assertEqual(project["final"]["sessions"]["queue"]["state"], {"completed": 4, "backlog": 2, "waiting": 14})

    @unittest.skipUnless(SDK_PYTHON, "Set OPTPILOT_TEST_SIMCRAFT_PYTHON to the pinned SDK interpreter.")
    def test_same_model_drives_native_and_external_policies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.scaffold(root, "--interactive")
            check = """
import interactive
import model
from optpilot.simcraft import run
assert interactive.INTERFACE is model.INTERFACE
assert interactive.INITIAL_SCHEMA is model.INITIAL_SCHEMA
for ticks in (1, 4, 100):
    initial = {"arrivals": 6, "ticks": ticks}
    for capacity in (1, 2):
        standalone = model.build(initial, capacity=capacity)
        try:
            standalone.advance(ticks)
            native = model.finish(standalone)
        finally:
            standalone.close()
        result = run(model, initial, lambda observation: capacity)
        assert result["metrics"] == native["metrics"]
        assert result["events"] == native["events"]
        assert [row["at"] for row in result["decisions"]] == list(range(ticks))
actions = iter((1, 2, 1, 2))
alternating = run(model, model.INITIAL, lambda observation: next(actions))
assert alternating["metrics"] == {"completed": 6, "backlog": 0, "waiting": 10}
assert [e["completed"] for e in alternating["events"]] == [1, 3, 4, 6]
"""
            subprocess.run([SDK_PYTHON, "-c", check], check=True, timeout=30, cwd=root / "simulation",
                           env={**os.environ, "PYTHONPATH": str(EXAMPLE.parents[1] / "src")})

    @unittest.skipUnless(SDK_PYTHON, "Set OPTPILOT_TEST_SIMCRAFT_PYTHON to the pinned SDK interpreter.")
    def test_sdk_check_rejects_shadow_package_before_import(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.scaffold(root)
            shadow = root / "simulation" / "simcraft_worlds.py"
            shadow.write_text('raise RuntimeError("unexpected shadow import")', encoding="utf-8")
            result = subprocess.run([SDK_PYTHON, root / "simulation" / "worker.py", "--capabilities"],
                                    capture_output=True, text=True, timeout=20)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("outside the checked installation", result.stderr)
            self.assertNotIn("unexpected shadow import", result.stderr)

    @unittest.skipUnless(SDK_PYTHON, "Set OPTPILOT_TEST_SIMCRAFT_PYTHON to the pinned SDK interpreter.")
    def test_interactive_queue_recovers_original_decisions_and_events(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.scaffold(root, "--interactive")
            subprocess.run(
                [SDK_PYTHON, "-m", "unittest", "_simcraft_interactive_qualification"],
                cwd=Path(__file__).resolve().parent, check=True, timeout=30,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, [
                    EXAMPLE.parents[1] / "src", root / "simulation",
                ]))},
            )

    @unittest.skipUnless(SDK_PYTHON and os.name == "posix", "Set the pinned SDK interpreter on a POSIX host.")
    def test_shared_queue_hands_off_control_on_the_real_callback_host(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.scaffold(root, "--interactive")
            result = subprocess.run([SDK_PYTHON, EXAMPLE / "run.py", "verify-shared", root], check=True,
                capture_output=True, text=True, timeout=30, env={**os.environ, "PYTHONPATH": str(EXAMPLE.parents[1] / "src")})
            report = json.loads(result.stdout)
            self.assertEqual(report["capacities"], [1, 2, 1, 2])
            self.assertEqual(report["event_times"], {"creator": [1, 2, 3, 4], "peer": [1, 2, 3]})
            self.assertEqual(len(set(report["shared_event_sources"])), 3)
            self.assertEqual(report["result"], {"completed": 6, "backlog": 0, "waiting": 10})
            evidence = Path(report["evidence_directory"])
            self.assertEqual(json.loads((evidence / "report.json").read_text(encoding="utf-8")), report)
            self.assertTrue((evidence / "receipts.sqlite3").is_file())
            self.assertFalse(list((evidence / "adapter").glob("run-*")))

    @unittest.skipUnless(SDK_IMAGE, "Set OPTPILOT_TEST_SIMCRAFT_IMAGE to the local fixed SDK Docker image ID.")
    def test_scores_use_real_calls_and_reuse_the_same_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.scaffold(root)
            result = subprocess.run([sys.executable, EXAMPLE / "run.py", "run", root, "--image", SDK_IMAGE],
                                    capture_output=True, text=True, timeout=870)
            self.assertEqual(result.returncode, 0, result.stderr)
            summary = json.loads(result.stdout)
            self.assert_reference_evidence(root, summary)

    def assert_reference_evidence(self, root, summary):
        store = root / "ledger"
        for reference in summary["evaluations"].values():
            value = read_definition(store, reference)["document"]
            self.assertEqual(value["spec"]["environments"], {"queue": summary["environment"]})
        with database(store) as db:
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores ORDER BY accepted_order")]
            calls = [json.loads(row[0]) for row in db.execute("SELECT state_json FROM evaluation_calls")]
            measurements = [dict(row) for row in db.execute("SELECT status,record_ids_json FROM evaluation_measurements")]
            systems = db.execute("SELECT COUNT(DISTINCT system_id) FROM evaluation_connections").fetchone()[0]
            runs = [row[0] for row in db.execute("SELECT sealed_at FROM evaluation_runs")]
        self.assertCountEqual([score["value"] for score in scores], [{"completed": 4}, {"completed": 6}, {"waiting": 14}, {"waiting": 6}])
        self.assertEqual([row["status"] for row in calls], ["succeeded"] * 4)
        self.assertEqual([row["status"] for row in measurements], ["completed"] * 4)
        self.assertTrue(all(json.loads(row["record_ids_json"]) for row in measurements))
        self.assertEqual(systems, 2)
        self.assertEqual(len(runs), 2)
        self.assertTrue(all(value is not None for value in runs))
