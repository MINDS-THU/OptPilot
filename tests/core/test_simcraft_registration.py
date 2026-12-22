import json
import os
import subprocess
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from optpilot._experiment_store import read_database
from optpilot._simcraft_snapshot import capture
from optpilot._simcraft_registration import commit_snapshot, restore, selected
from optpilot.simcraft import describe
from catalog.simcraft_queue.simulation import model


class Registration(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = self.root / ".optpilot/experiments"
        self.config = {"name": "Demo", "entrypoint": "model:build", "optpilot": {
            "runtime": "simcraft-physics-1", "id": "demo", "modelFiles": ["model.py"],
            "live": {"server": "serve.py", "page": "view/index.html", "files": ["view/*.css"]},
            "tests": ["tests/**/*.py"], "interaction": "controls.json"}}
        self.write()
        copyfile(model.__file__, self.root / "model.py")
        for name in ("serve.py", "view/index.html", "view/theme.css", "tests/test_it.py", "controls.json"):
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_text("{}")
        self.probe = {"contract": describe(model), "simcraft": {"version": "1.0", "sha256": "a" * 64}}

    def write(self):
        (self.root / "workbench.json").write_text(json.dumps(self.config))

    def save(self, trial=True, **kwargs):
        return commit_snapshot(self.store, capture(self.root), self.probe, workspace="w",
                               revision=1, recipe="r", trial={"samples": 3} if trial else None, **kwargs)

    def test_group_identity_and_restore(self):
        with patch("optpilot.callback_adapter_runtime.resolve_callback_host", side_effect=RuntimeError):
            first = self.save()
        self.assertEqual(first, self.save())
        self.assertEqual(first, selected(self.store, first["environment"]))
        self.config["name"] = "Renamed"
        self.write()
        title = self.save()
        self.assertEqual(first["resources"], title["resources"])
        (self.root / "tests/test_it.py").write_text("new tests")
        changed = self.save()
        self.assertNotEqual(title["digest"], changed["digest"])
        self.assertEqual(title["resources"], changed["resources"])
        (self.root / "view/theme.css").write_text("red")
        ui = self.save()
        self.assertNotEqual(first["resources"], ui["resources"])
        self.assertEqual(first["environment"], ui["environment"])
        (self.root / "view/theme.css").unlink()
        destination = self.root / "restored"
        restore(self.store, ui["environment"], ui["commitId"], destination)
        self.assertEqual((destination / "view/theme.css").read_text(), "red")
        self.assertFalse((destination / "tests").exists())
        self.assertNotIn("optpilot", json.loads((destination / "workbench.json").read_text()))
        with self.assertRaises(ValueError):
            restore(self.store, first["environment"], first["commitId"], self.root / "stale")

    def test_target_assigns_revisions_and_rolls_back(self):
        first = self.save()
        (self.root / "model.py").write_text("# modified")
        def revoked():
            raise RuntimeError("cancelled")
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.save(guard=revoked)
        self.assertEqual(first, selected(self.store))
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0], 2)
        second = self.save(trial=False)
        self.assertEqual(second["revision"], 2)
        self.assertEqual(first["interface"], second["interface"])
        self.assertIsNone(second["resources"])
        self.assertEqual(second["controls"], "unverified")

    def test_workspaces_with_the_same_model_id_do_not_share_revision_history(self):
        first = self.save()
        (self.root / "model.py").write_text("# another workspace")
        second = commit_snapshot(self.store, capture(self.root), self.probe, workspace="w2",
                                 revision=1, recipe="r")
        self.assertEqual(second["revision"], 1)
        self.assertNotEqual(second["interface"], first["interface"])
        self.assertEqual(selected(self.store, first["environment"]), first)

    def test_reject_stale_missing_unsafe_inputs_without_writes(self):
        snap = capture(self.root)
        self.assertIsNone(selected(self.store))
        (self.root / "model.py").write_text("# changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            capture(self.root, snap.digest)
        for name in ("../model.py", ".env", "serve.py", "view/*.missing", "/tmp/other", "file:bad"):
            self.config["optpilot"]["modelFiles"] = [name]
            self.write()
            with self.subTest(name=name), self.assertRaises(ValueError):
                capture(self.root)
        self.assertFalse(self.store.exists())

    def test_replayed_receipt_cannot_select_older_live_resources(self):
        first = self.save()
        css = self.root / "view/theme.css"
        css.write_text("new")
        latest = self.save()
        css.write_text("{}")
        self.assertEqual(self.save(), first)
        self.assertEqual(selected(self.store, first["environment"]), latest)

    def test_deployment_and_interface_version_boundaries(self):
        first = self.save()
        self.probe["simcraft"]["sha256"] = "b" * 64
        second = commit_snapshot(self.store, capture(self.root), self.probe, workspace="w",
                                 revision=2, recipe="updated")
        self.assertEqual(first["environment"], second["environment"])
        self.assertEqual(first["interface"], second["interface"])
        self.assertNotEqual(first["commitId"], second["commitId"])
        self.assertEqual(second["controls"], "unverified")
        self.probe["contract"]["interface"]["spec"]["events"]["queue_tick"]["schema"]["title"] = "Tick"
        third = self.save()
        self.assertNotEqual(first["interface"], third["interface"])
        self.assertNotEqual(first["environment"], third["environment"])
        self.assertEqual(third["revision"], 2)

    def test_reject_unavailable_initial_schema_before_writes(self):
        self.probe["contract"]["initial_schema"]["properties"]["unselected"] = {"$ref": "absent.json"}
        with self.assertRaises(ValueError):
            self.save()
        self.assertFalse(self.store.exists())

    def test_capture_detects_edit_to_an_earlier_file(self):
        from optpilot import _simcraft_snapshot as ss

        read = ss._capture_file
        def with_edit(name, *args, **kwargs):
            data = read(name, *args, **kwargs)
            if str(name).endswith("theme.css"):
                (self.root / "model.py").write_text("# changed while collecting CSS")
            return data
        with patch.object(ss, "_capture_file", with_edit), self.assertRaisesRegex(ValueError, "changed"):
            capture(self.root)

    def test_first_commit_failure_leaves_no_pair_or_blobs(self):
        with patch("optpilot._simcraft_registration._save_definition_record", side_effect=RuntimeError("injected")):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.save()
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM blobs").fetchone()[0], 0)
        self.assertIsNone(selected(self.store))

    def test_validate_declared_inputs_and_nested_assets_before_probe(self):
        page = self.root / "view/index.html"
        css = self.root / "view/theme.css"
        page.write_text('<link rel="stylesheet" href="./theme.css?v=1"><img src="data:,">')
        for rule in ['"extra.css"', 'url(extra.css)', 'url("extra.css")']:
            css.write_text(f'/* url(missing) */ @import {rule};')
            with self.subTest(rule=rule), self.assertRaisesRegex(ValueError, "extra.css"):
                capture(self.root)
        (self.root / "view/extra.css").write_text('body {background:url("/view/bg.jpg#frag")}')
        (self.root / "view/bg.jpg").write_bytes(b"fixture")
        with self.assertRaisesRegex(ValueError, "bg.jpg"):
            capture(self.root)
        self.config["optpilot"]["live"]["files"].append("view/bg.jpg")
        self.write()
        self.assertIn("view/bg.jpg", capture(self.root).groups["live"])
        for tag in ('<img srcset="data:image/png,inline 1x,missing.jpg 2x">',
                    '<link rel="preload" as="image" imagesrcset="bg.jpg, missing.jpg 2x">'):
            page.write_text(tag)
            with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, "missing.jpg"):
                capture(self.root)
        for asset in ["missing.js", "https://example.com/s.js", "//example.com/s.js",
                      "%2e%2e/%2e%2e/secret", "../.hidden", "tests/test_it.py"]:
            page.write_text(f'<script src="{asset}"></script>')
            with self.subTest(asset=asset), self.assertRaises(ValueError):
                capture(self.root)
        self.assertFalse(self.store.exists())

    def test_reject_duplicate_case_aliased_and_unreadable_paths(self):
        for name in ["unknown.py", "MODEL.py", "nul.py", "view/../model.py"]:
            self.config["optpilot"]["modelFiles"] = [name]
            self.write()
            with self.subTest(name=name), self.assertRaises(ValueError):
                capture(self.root)
        (self.root / "workbench.json").write_text('{"name":"a","name":"b"}')
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            capture(self.root)

    def test_reject_hardlink_and_symlink_ancestors(self):
        try:
            os.link(self.root / "model.py", self.root / "hardlink.py")
            with self.assertRaisesRegex(ValueError, "Linked"):
                capture(self.root)
            (self.root / "hardlink.py").unlink()
            (self.root / "alias").symlink_to(self.root / "view", target_is_directory=True)
        except OSError:
            self.skipTest("link creation not supported")
        self.config["optpilot"]["modelFiles"] = ["alias/theme.css"]
        self.write()
        with self.assertRaises(ValueError):
            capture(self.root)

    @unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_SIMCRAFT_PYTHON"),
                         "Requires POSIX and a staged SimCraft interpreter")
    def test_real_callback_is_resolved_only_in_registered_interpreter(self):
        worker = Path(__file__).with_name("_simcraft_deployment_check.py")
        command = [os.environ["OPTPILOT_TEST_SIMCRAFT_PYTHON"], "-IB", str(worker), str(self.root)]
        subprocess.run(command, check=True, timeout=60)

    def test_reject_links_and_case_collisions(self):
        self.config["optpilot"]["modelFiles"] = ["link.py"]
        self.write()
        try:
            (self.root / "link.py").symlink_to("model.py")
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises(ValueError):
            capture(self.root)
        self.assertFalse(self.store.exists())
