"""Local backend contracts and conservative physical submission recovery."""

from pathlib import Path
import base64
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from optpilot._docker_execution_contract import EXECUTION_COUNT_METER, MAX_JSON, MAX_SCORE_STDIN_BYTES
from optpilot._native_docker_engine import (
    DockerEngineAuthorityError, DockerEngineCreateNotDispatched, DockerEngineCreateUnconfirmed,
    DockerEngineStartNotDispatched, DockerEngineStartUnconfirmed,
)
from optpilot.definition_resources import freeze_directory, materialize_resource
from optpilot.docker_execution_backend import DockerExecutionBackend, SubmissionConflict
from optpilot._docker_execution_resources import capture, stage
from optpilot._worker_process import ProcessOutput
from optpilot.sdk.protocol import encode_json


# Exact existing image used only by opt-in real tests below/in the sibling file.
IMAGE = "sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337"


@unittest.skipUnless(os.name == "posix", "POSIX-only backend authority")
class DockerBackendTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = self.root / "store"
        source = self.root / "source"
        source.mkdir()
        (source / "main.py").write_text("print('null')\n")
        self.source = freeze_directory(self.store, source)
        self.input = {"source": self.source, "command": ["python3", "main.py"], "stdin": None, "resources": []}
        self.backend = self.open()
        self.addCleanup(self.writable)

    def writable(self):
        for directory, _, _ in os.walk(self.root):
            os.chmod(directory, 0o755)

    def open(self, **kwargs):
        return DockerExecutionBackend(self.root / "backend", resource_store=self.store,
                                      image_id=IMAGE, **kwargs)

    def prepared(self, limits=None):
        with patch.object(self.backend, "_connect"):
            prepared = self.backend.prepare(self.input, limits)
        self.assertTrue(prepared["ready"], prepared)
        return prepared

    def deadline_request(self):
        with patch("optpilot.docker_execution_backend.time", return_value=90):
            return self.prepared([{"meter": "wall_time_seconds", "deadline": 100, "enforcement": "admission"}])["request"]

    def enable_count(self):
        self.backend = DockerExecutionBackend(self.root / "count-backend", resource_store=self.store,
                                              image_id=IMAGE, meter_execution_count=True)

    def native(self, status):
        return {"Id": "original-native", "State": {"Status": status}, "Image": IMAGE, "Created": "1970-01-01T00:01:35Z"}

    def test_readiness_rechecks_daemon_os_and_image_on_recovery(self):
        endpoint = "unix://" + str(self.root / "docker.sock")
        socket_path = Path(endpoint[7:])
        socket_path.touch()
        info = {"id": "original-daemon", "os": "linux"}
        image = {"Id": IMAGE, "Os": "linux"}
        with patch.dict(os.environ, {"DOCKER_HOST": endpoint}), \
                patch("optpilot.docker_execution_backend.stat.S_ISSOCK", return_value=True):
            with patch.object(self.backend, "_json_command", side_effect=[info, [image]]) as command:
                self.assertEqual(self.backend._connect(), image)
                self.assertEqual(command.call_count, 2)
                self.assertEqual(command.call_args_list[0].args[0][0], "info")
                self.assertEqual(command.call_args_list[1].args[0], ["image", "inspect", IMAGE])
            with self.backend.journal.database() as db:
                self.assertEqual(json.loads(db.execute("SELECT endpoint FROM provider").fetchone()[0]),
                                 {"endpoint": endpoint, "daemon_id": "original-daemon"})

            reopened = self.open()
            for other, error in (({"id": "new-daemon", "os": "linux"}, SubmissionConflict),
                                 ({"id": "original-daemon", "os": "windows"}, ValueError),
                                 ({"os": "linux"}, ValueError)):
                with self.subTest(info=other), patch.object(reopened, "_json_command", return_value=other) as command:
                    with self.assertRaises(error):
                        reopened._connect()
                    self.assertEqual(command.call_count, 1)

            with patch.object(reopened, "_json_command", side_effect=[info, [{**image, "Id": "different"}]]):
                with self.assertRaisesRegex(ValueError, "fixed local Linux image"):
                    reopened._connect()

    def test_opted_in_native_reader_freezes_daemon_socket_and_api_identity(self):
        endpoint = "unix://" + str(self.root / "docker.sock")
        Path(endpoint[7:]).touch()
        backend = DockerExecutionBackend(self.root / "native-engine", resource_store=self.store, image_id=IMAGE,
                                        native_engine_reads=True)
        identity = SimpleNamespace(endpoint=endpoint, daemon_id="original-daemon", server_version="29.5.3",
                                   server_api_version="1.54", api_version="1.41")
        image = {"Id": IMAGE, "Os": "linux", "Config": {"Volumes": None}}
        with patch.dict(os.environ, {"DOCKER_HOST": endpoint}), \
                patch("optpilot.docker_execution_backend.stat.S_ISSOCK", return_value=True), \
                patch("optpilot.docker_execution_backend.NativeDockerEngine") as reader:
            first = reader.return_value
            first.identity.return_value = identity
            first.inspect_image.return_value = image
            with patch.object(backend, "_json_command", return_value={
                    "id": "original-daemon", "os": "linux", "version": "29.5.3"}) as cli:
                self.assertEqual(backend._connect(), image)
                cli.assert_called_once_with(["info", "--format",
                    '{"id":{{json .ID}},"os":{{json .OSType}},"version":{{json .ServerVersion}}}'],
                    _verify_engine=False)
            stored = backend.journal.endpoint_identity()
            self.assertEqual(stored, {"endpoint": endpoint, "daemon_id": "original-daemon",
                "resolved_endpoint": endpoint, "server_version": "29.5.3", "server_api_version": "1.54",
                "api_version": "1.41"})
            self.assertIn("native_engine_reads", backend.config)
            self.assertTrue(backend.describe()["backend_id"])
            with self.assertRaises(SubmissionConflict):
                DockerExecutionBackend(backend.directory, resource_store=self.store, image_id=IMAGE)

            reopened = DockerExecutionBackend(backend.directory, resource_store=self.store, image_id=IMAGE,
                                              native_engine_reads=True)
            second = reader.return_value
            second.identity.return_value = identity
            second.inspect_image.return_value = image
            with patch.object(reopened, "_json_command") as cli:
                self.assertEqual(reopened._connect(), image)
                cli.assert_not_called()
            reader.assert_called_with(endpoint, expected_daemon_id="original-daemon",
                                      expected_server_version="29.5.3", max_json_bytes=MAX_JSON)

            second.identity.return_value = SimpleNamespace(**{**identity.__dict__, "api_version": "1.42"})
            with self.assertRaises(SubmissionConflict):
                reopened._connect()
            self.assertTrue(second.close.called)

            reopened._engine_reader = second
            second.identity.side_effect = DockerEngineAuthorityError("replacement socket")
            with self.assertRaises(DockerEngineAuthorityError):
                reopened._connect()

    def test_missing_engine_and_limits_and_invalid_input_are_not_ready(self):
        absent = DockerExecutionBackend(self.root / "absent", resource_store=self.store, image_id=IMAGE,
                                        docker_command=str(self.root / "missing-docker"))
        self.assertFalse(absent.prepare(self.input, [])["ready"])
        with patch.object(self.backend, "_connect") as connect:
            self.assertFalse(self.backend.prepare(self.input, [{"meter": "wall_time_seconds"}])["ready"])
            self.assertFalse(self.backend.prepare({**self.input, "extra": True}, [])["ready"])
            connect.assert_not_called()

    def test_only_opted_in_score_accepts_large_stdin_and_checks_the_escaped_guardian_request(self):
        score_backend = DockerExecutionBackend(self.root / "score-backend", resource_store=self.store,
                                               image_id=IMAGE, enable_score_inputs=True)
        input = {**self.input, "stdin": {"records": ["é" * 2048] * 560}}
        with patch.object(self.backend, "_connect"), patch.object(score_backend, "_connect"):
            self.assertFalse(self.backend.prepare_score(input)["ready"])
            self.assertFalse(score_backend.prepare(input)["ready"])
            prepared = score_backend.prepare_score(input)
            self.assertTrue(prepared["ready"], prepared["issues"])
            self.assertEqual(prepared["request"]["stdin_profile"], "score")
            stdin = "\x00" * (MAX_SCORE_STDIN_BYTES // 6 - 1)
            command = ["\\" * 16384] * 112
            input = {**self.input, "stdin": stdin, "command": command}
            self.assertLess(len(encode_json(input, max_bytes=MAX_JSON)), MAX_JSON)
            self.assertLess(len(encode_json(stdin, max_bytes=MAX_SCORE_STDIN_BYTES)), MAX_SCORE_STDIN_BYTES)
            self.assertFalse(score_backend.prepare_score(input)["ready"])

    def test_admission_deadline_is_fixed_and_hard_limits_are_unsupported(self):
        request = self.deadline_request()
        self.assertEqual(request["deadline"], 100)
        self.assertNotIn("deadline", self.prepared()["request"])
        self.assertEqual(self.backend.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
        limit = {"meter": "wall_time_seconds", "deadline": 100, "enforcement": "admission"}
        bad_limits = (
            [{**limit, "enforcement": "hard"}], [{**limit, "meter": "tokens"}], [limit, limit],
            [{**limit, "limit": 3}], [{**limit, "deadline": True}], [{**limit, "deadline": float("inf")}],
            [{**limit, "deadline": 2 ** 1024}],
        )
        with patch("optpilot.docker_execution_backend.time", return_value=90), patch.object(self.backend, "_connect") as connect:
            for limits in bad_limits:
                with self.subTest(limits=limits):
                    self.assertFalse(self.backend.prepare(self.input, limits)["ready"])
            connect.assert_not_called()
        with patch("optpilot.docker_execution_backend.time", return_value=100), patch.object(self.backend, "_connect") as connect:
            self.assertFalse(self.backend.prepare(self.input, [limit])["ready"])
            connect.assert_not_called()

    def test_execution_count_is_a_fixed_opt_in_with_one_start_estimate(self):
        self.assertNotIn(EXECUTION_COUNT_METER, self.backend.describe()["meters"])
        hard = {"meter": EXECUTION_COUNT_METER, "limit": 1, "enforcement": "hard"}
        self.assertFalse(self.backend.prepare(self.input, [hard])["ready"])
        self.enable_count()
        self.assertEqual(self.backend.describe()["meters"][EXECUTION_COUNT_METER],
                         {"unit": "executions", "enforcement": ["admission", "hard"]})
        self.assertEqual(self.backend.binding(self.store)["config"]["meter_execution_count"], True)
        self.assertEqual(self.prepared()["estimates"], {EXECUTION_COUNT_METER: 1})
        admission = {**hard, "enforcement": "admission"}
        wall = {"meter": "wall_time_seconds", "deadline": 100, "enforcement": "admission"}
        with patch("optpilot.docker_execution_backend.time", return_value=95):
            request = self.prepared([admission, wall, {**hard, "limit": 2}])["request"]
        self.assertEqual(request["deadline"], 100)
        self.assertEqual(request["execution_count_limits"], {"admission": 1, "hard": 2})
        with patch.object(self.backend, "_connect") as connect:
            for limits in ([{**hard, "limit": 0.9}], [{**hard, "limit": True}], [hard, hard],
                           [{**hard, "limit": float("inf")}], [{**hard, "enforcement": "observe"}]):
                with self.subTest(limits=limits):
                    self.assertFalse(self.backend.prepare(self.input, limits)["ready"])
            connect.assert_not_called()
        with self.assertRaises(SubmissionConflict):
            DockerExecutionBackend(self.backend.directory, resource_store=self.store, image_id=IMAGE)

    def test_execution_count_preserves_unknown_after_lost_start_and_zero_for_durable_rejection(self):
        self.enable_count()
        request = self.deadline_request()
        with patch("optpilot.docker_execution_backend.time", return_value=100):
            self.assertEqual(self.backend.submit("deadline-zero", request)["status"], "rejected")
        self.assertEqual(self.backend.budget_usage("deadline-zero"), [])
        self.assertIsNone(self.backend.budget_usage("unknown-submission"))

        created = self.native("created")
        with patch("optpilot.docker_execution_backend.time", return_value=95), patch.object(self.backend, "_connect"), \
                patch.object(self.backend, "_inspect", return_value=created), \
                patch.object(self.backend, "_command", side_effect=[ProcessOutput(0, b"", b"", 0), TimeoutError()]):
            self.assertTrue(self.backend.submit("lost-count-start", request)["uncertainty"])
        self.assertIsNone(self.backend.budget_usage("lost-count-start", "original-native"))
        terminal = {**created, "State": {"Status": "exited", "ExitCode": 0,
                                        "StartedAt": "1970-01-01T00:01:36Z", "FinishedAt": "1970-01-01T00:01:37Z"}}
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect", return_value=terminal), \
                patch.object(self.backend, "_command", side_effect=OSError):
            self.assertEqual(self.backend.inspect("lost-count-start")["status"], "succeeded")
            result = self.backend.results("original-native")
        usage = self.backend.budget_usage("lost-count-start", "original-native")
        self.assertEqual(result["status"], "pending")
        self.assertEqual(usage, [record for record in result["usage"] if record["meter"] == EXECUTION_COUNT_METER])
        self.assertEqual([record["amount"] for record in usage], [1])
        meter_backend = DockerExecutionBackend(self.backend.directory, resource_store=self.store,
                                               image_id=IMAGE, meter_execution_count=True)
        self.assertEqual(meter_backend.budget_usage("lost-count-start", "original-native"), usage)
        with self.assertRaises(SubmissionConflict):
            meter_backend.budget_usage("lost-count-start", "unrelated-native-id")

    def test_expired_submission_is_durable_without_contacting_docker(self):
        request = self.deadline_request()
        with patch("optpilot.docker_execution_backend.time", return_value=100), patch.object(self.backend, "_connect") as connect:
            state = self.backend.submit("expired", request)
            self.assertEqual(state, {"status": "rejected", "uncertainty": False, "native": {
                "reason": "deadline_expired", "deadline": 100, "observed_at": 100, "prevented": "create"}})
            connect.assert_not_called()
        reopened = self.open()
        with patch.object(reopened, "_connect") as connect:
            self.assertEqual(reopened.submit("expired", request), state)
            self.assertEqual(reopened.inspect("expired"), state)
            self.assertEqual(reopened.submission_result("expired")["status"], "unavailable")
            with self.assertRaises(SubmissionConflict):
                reopened.submit("expired", {**request, "deadline": 101})
            with self.assertRaises(SubmissionConflict):
                reopened.inspect("expired", "another-native-id")
            connect.assert_not_called()

    def test_deadline_is_rechecked_after_committing_fresh_dispatch_intent(self):
        request = self.deadline_request()
        original_save = self.backend.journal.save
        now = 90

        def save(submission, job, **kwargs):
            nonlocal now
            original_save(submission, job, **kwargs)
            if job["phase"] == "create_intent":
                now = 100

        with patch("optpilot.docker_execution_backend.time", side_effect=lambda: now), patch.object(self.backend, "_connect"), \
                patch.object(self.backend.journal, "save", side_effect=save), patch.object(self.backend, "_command") as command:
            self.assertEqual(self.backend.submit("slow-commit", request)["status"], "rejected")
            self.assertEqual(self.backend.journal.read("slow-commit")["phase"], "deadline_rejected")
            command.assert_not_called()

    def test_lost_create_reconciles_beyond_cutoff_and_prevents_original_first_start(self):
        request = self.deadline_request()
        with patch("optpilot.docker_execution_backend.time", return_value=95), patch.object(self.backend, "_connect"), \
                patch.object(self.backend, "_command", side_effect=TimeoutError) as command:
            self.assertTrue(self.backend.submit("late-create", request)["uncertainty"])
            self.assertEqual(command.call_args.args[0][:2], ["container", "create"])
        reopened = self.open()
        with patch("optpilot.docker_execution_backend.time", return_value=101), patch.object(reopened, "_connect"), \
                patch.object(reopened, "_inspect", side_effect=[OSError(), self.native("created"), self.native("created")]), \
                patch.object(reopened, "_command") as command:
            self.assertTrue(reopened.submit("late-create", request)["uncertainty"])
            state = reopened.submit("late-create", request)
            self.assertEqual(state["status"], "rejected")
            self.assertEqual(state["native"]["prevented"], "start")
            self.assertEqual(state["backend_execution_id"], "original-native")
            self.assertEqual(reopened.inspect("late-create", "original-native"), state)
            self.assertEqual(reopened.results("original-native")["status"], "unavailable")
            self.assertFalse(reopened.cancel("original-native")["accepted"])
            command.assert_not_called()

    def test_lost_start_is_still_reconciled_after_cutoff(self):
        request = self.deadline_request()
        with patch("optpilot.docker_execution_backend.time", return_value=95), patch.object(self.backend, "_connect"), \
                patch.object(self.backend, "_inspect", return_value=self.native("created")), \
                patch.object(self.backend, "_command", side_effect=[ProcessOutput(0, b"", b"", 0), TimeoutError()]) as command:
            self.assertTrue(self.backend.submit("late-start", request)["uncertainty"])
            self.assertEqual(command.call_args.args[0][:2], ["container", "start"])
        reopened = self.open()
        with patch("optpilot.docker_execution_backend.time", return_value=101), patch.object(reopened, "_connect"), \
                patch.object(reopened, "_inspect", side_effect=[self.native("created"), self.native("running")]), \
                patch.object(reopened, "_command") as command:
            self.assertTrue(reopened.submit("late-start", request)["uncertainty"])
            state = reopened.submit("late-start", request)
            self.assertEqual(state["status"], "running")
            self.assertEqual(state["backend_execution_id"], "original-native")
            command.assert_not_called()

    def native_backend(self):
        return DockerExecutionBackend(self.root / "native-start", resource_store=self.store, image_id=IMAGE,
                                      native_engine_reads=True)

    def native_create_response(self, backend, submission, container):
        def create(name, configuration, *, before_dispatch):
            self.assertEqual(name, backend._name(submission))
            self.assertEqual(configuration["Image"], IMAGE)
            self.assertEqual(backend.journal.read(submission)["phase"], "staged")
            self.assertTrue(before_dispatch())
            self.assertEqual(backend.journal.read(submission)["phase"], "create_intent")
            return 201, container
        return create

    def test_native_create_unavailable_before_gate_can_resume_without_duplicate_submission(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        submission, container = "recover-create", "a" * 64
        created = {**self.native("created"), "Id": container}
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = DockerEngineCreateNotDispatched
            self.assertTrue(self.backend.submit(submission, request)["uncertainty"])
            self.assertEqual(self.backend.journal.read(submission)["phase"], "staged")
            engine.start_container.assert_not_called()
        reopened = self.native_backend()
        with patch.object(reopened, "_connect"), patch.object(reopened, "_engine_reader") as engine, \
                patch.object(reopened, "_inspect", return_value=created):
            engine.create_container.side_effect = self.native_create_response(reopened, submission, container)
            engine.start_container.side_effect = DockerEngineStartNotDispatched
            self.assertEqual(reopened.submit(submission, request)["backend_execution_id"], container)
            engine.create_container.assert_called_once()
        with reopened.journal.database() as db:
            receipts = [json.loads(row[0]) for row in db.execute("SELECT value FROM evidence WHERE kind='create_receipt'")]
        self.assertEqual(receipts, [{"container_id": container, "http_status": 201, "transport": "docker_engine"}])

    def test_native_create_lost_after_gate_reconciles_exact_name_without_second_create(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        submission = "lost-create"

        def lose_after_gate(name, configuration, *, before_dispatch):
            self.assertTrue(before_dispatch())
            raise DockerEngineCreateUnconfirmed

        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = lose_after_gate
            self.assertTrue(self.backend.submit(submission, request)["uncertainty"])
        reopened = self.native_backend()
        created = {**self.native("created"), "Id": "a" * 64}
        with patch.object(reopened, "_connect"), patch.object(reopened, "_engine_reader") as engine, \
                patch.object(reopened, "_inspect", side_effect=[OSError(), created, created]) as inspect:
            engine.start_container.side_effect = DockerEngineStartNotDispatched
            self.assertTrue(reopened.submit(submission, request)["uncertainty"])
            self.assertEqual(reopened.submit(submission, request)["backend_execution_id"], created["Id"])
            self.assertEqual(inspect.call_args_list[0].args[0], reopened._name(submission))
            self.assertEqual(inspect.call_args_list[1].args[0], reopened._name(submission))
            engine.create_container.assert_not_called()

    def intent_rows(self, kind="create_intent"):
        with self.backend.journal.database() as db:
            return [{**dict(row), "value": json.loads(row["value"])} for row in db.execute(
                "SELECT * FROM evidence WHERE kind=? ORDER BY sequence", (kind,))]

    def test_creation_intent_and_phase_are_committed_before_dispatch(self):
        self.backend = self.native_backend()
        self.backend.journal.endpoint({"endpoint": "unix:///original.sock", "daemon_id": "original-daemon"})
        request = self.prepared()["request"]
        def create(name, configuration, *, before_dispatch):
            self.assertTrue(before_dispatch())
            intent, = self.intent_rows()
            self.assertEqual(self.backend.journal.read("intent")["phase"], "create_intent")
            self.assertEqual(intent["value"], self.backend._creation_intent("intent", self.backend.journal.read("intent")))
            self.assertEqual(intent["value"]["configuration"], configuration)
            self.assertEqual(intent["value"]["endpoint"]["daemon_id"], "original-daemon")
            raise DockerEngineCreateUnconfirmed
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = create
            self.assertTrue(self.backend.submit("intent", request)["uncertainty"])
        self.assertEqual(len(self.intent_rows()), 1)
        self.assertEqual(self.intent_rows("create_receipt"), [])

    def test_failed_intent_save_before_commit_cannot_dispatch_or_leave_memory_intent(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        original = self.backend.journal.save
        dispatched = []
        def save(submission, job, **kwargs):
            if kwargs.get("kind") == "create_intent":
                raise OSError("before commit")
            original(submission, job, **kwargs)
        def create(name, configuration, *, before_dispatch):
            before_dispatch()
            dispatched.append(name)
            raise DockerEngineCreateUnconfirmed
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine, \
                patch.object(self.backend.journal, "save", side_effect=save):
            engine.create_container.side_effect = create
            self.assertTrue(self.backend.submit("save-failure", request)["uncertainty"])
        self.assertEqual(dispatched, [])
        self.assertEqual(self.backend.journal.read("save-failure")["phase"], "staged")
        self.assertEqual(self.intent_rows(), [])
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = create
            self.assertTrue(self.backend.submit("save-failure", request)["uncertainty"])
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(len(self.intent_rows()), 1)

    def test_committed_intent_save_error_does_not_roll_back_or_redispatch(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        original = self.backend.journal.save
        def save(submission, job, **kwargs):
            original(submission, job, **kwargs)
            if kwargs.get("kind") == "create_intent":
                raise OSError("after commit")
        def create(name, configuration, *, before_dispatch):
            before_dispatch()
            self.fail("create bytes must not be sent after save raised")
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine, \
                patch.object(self.backend.journal, "save", side_effect=save):
            engine.create_container.side_effect = create
            self.assertTrue(self.backend.submit("committed", request)["uncertainty"])
        self.assertEqual(self.backend.journal.read("committed")["phase"], "create_intent")
        reopened = self.native_backend()
        with patch.object(reopened, "_connect"), patch.object(reopened, "_engine_reader") as engine, \
                patch.object(reopened, "_inspect", side_effect=OSError("not observed")):
            self.assertTrue(reopened.submit("committed", request)["uncertainty"])
            engine.create_container.assert_not_called()
        self.assertEqual(len(self.intent_rows()), 1)

    def test_reconciled_creation_binds_original_intent_and_inspection_without_receipt(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        def lose(name, configuration, *, before_dispatch):
            self.assertTrue(before_dispatch())
            raise DockerEngineCreateUnconfirmed
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = lose
            self.backend.submit("recovered", request)
        before = self.intent_rows()
        created = {**self.native("created"), "Id": "a" * 64}
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine, \
                patch.object(self.backend, "_inspect", return_value=created):
            engine.start_container.side_effect = DockerEngineStartNotDispatched
            self.backend.submit("recovered", request)
            self.backend.submit("recovered", request)
            engine.create_container.assert_not_called()
        recovery, = self.intent_rows("create_reconciled")
        self.assertEqual(recovery["value"]["intent_sequence"], before[0]["sequence"])
        self.assertGreater(recovery["value"]["inspection_sequence"], before[0]["sequence"])
        self.assertEqual(recovery["value"]["container_id"], "a" * 64)
        self.assertEqual(self.intent_rows(), before)
        self.assertEqual(self.intent_rows("create_receipt"), [])

    def test_reconciliation_save_error_cannot_skip_or_duplicate_original_proof(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        def lose(name, configuration, *, before_dispatch):
            before_dispatch()
            raise DockerEngineCreateUnconfirmed
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = lose
            self.backend.submit("reconcile-save", request)
        original = self.backend.journal.save
        created = {**self.native("created"), "Id": "a" * 64}
        def save(submission, job, **kwargs):
            if kwargs.get("kind") == "create_reconciled":
                raise OSError("before recovery commit")
            original(submission, job, **kwargs)
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine, \
                patch.object(self.backend, "_inspect", return_value=created), \
                patch.object(self.backend.journal, "save", side_effect=save):
            self.backend.submit("reconcile-save", request)
            engine.start_container.assert_not_called()
        self.assertEqual(self.backend.journal.read("reconcile-save")["phase"], "create_intent")
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine, \
                patch.object(self.backend, "_inspect", return_value=created):
            engine.start_container.side_effect = DockerEngineStartNotDispatched
            self.backend.submit("reconcile-save", request)
            engine.create_container.assert_not_called()
        self.assertEqual(len(self.intent_rows("create_reconciled")), 1)

    def test_reconciliation_error_after_commit_keeps_one_proof_and_never_recreates(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        def lose(name, configuration, *, before_dispatch):
            before_dispatch()
            raise DockerEngineCreateUnconfirmed
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = lose
            self.backend.submit("reconcile-committed", request)
        original = self.backend.journal.save
        def save(submission, job, **kwargs):
            original(submission, job, **kwargs)
            if kwargs.get("kind") == "create_reconciled":
                raise OSError("after recovery commit")
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine, \
                patch.object(self.backend, "_inspect", return_value=self.native("created")), \
                patch.object(self.backend.journal, "save", side_effect=save):
            self.assertTrue(self.backend.submit("reconcile-committed", request)["uncertainty"])
            engine.start_container.assert_not_called()
        self.assertEqual(self.backend.journal.read("reconcile-committed")["phase"], "created")
        with self.backend.journal.database() as db:
            raw = db.execute("SELECT value FROM evidence WHERE submission=? AND kind='inspection' LIMIT 1",
                             ("reconcile-committed",)).fetchone()[0]
        self.assertIsInstance(raw, bytes)
        self.assertTrue(raw.startswith(b"Z"))
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine, \
                patch.object(self.backend, "_inspect", return_value=self.native("created")):
            engine.start_container.side_effect = DockerEngineStartNotDispatched
            self.backend.submit("reconcile-committed", request)
            engine.create_container.assert_not_called()
        self.assertEqual(len(self.intent_rows("create_reconciled")), 1)
        self.assertEqual(len(self.intent_rows()), 1)

    def test_recovery_rejects_original_intent_request_or_configuration_changes(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        def lose(name, configuration, *, before_dispatch):
            before_dispatch()
            raise DockerEngineCreateUnconfirmed
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = lose
            self.backend.submit("tampered", request)
        original, = self.intent_rows()
        for field, changed in [("request_digest", "0" * 64), ("name", "different"),
                               ("configuration", {"Image": IMAGE}), ("endpoint", {"daemon_id": "other"})]:
            with self.subTest(field=field):
                with self.backend.journal.database() as db:
                    db.execute("UPDATE evidence SET value=? WHERE sequence=?",
                               (json.dumps({**original["value"], field: changed}), original["sequence"]))
                    db.commit()
                with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine, \
                        patch.object(self.backend, "_inspect", return_value=self.native("created")):
                    with self.assertRaises(SubmissionConflict):
                        self.backend.submit("tampered", request)
                    engine.create_container.assert_not_called()
                    engine.start_container.assert_not_called()
        with self.assertRaises(SubmissionConflict):
            self.backend.submit("tampered", {**request, "input": {**request["input"], "stdin": "different"}})

    def test_deadline_rejection_before_create_has_no_dispatch_intent(self):
        request = self.deadline_request()
        with patch("optpilot.docker_execution_backend.time", return_value=101), patch.object(self.backend, "_connect"):
            self.assertEqual(self.backend.submit("already-expired", request)["status"], "rejected")
        self.assertEqual(self.intent_rows(), [])

    def test_legacy_recovery_does_not_backfill_missing_original_intent(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        def lose(name, configuration, *, before_dispatch):
            before_dispatch()
            raise DockerEngineCreateUnconfirmed
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = lose
            self.backend.submit("historical", request)
        with self.backend.journal.database() as db:
            db.execute("DELETE FROM evidence WHERE kind='create_intent'")
            db.commit()
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_engine_reader") as engine, \
                patch.object(self.backend, "_inspect", return_value=self.native("created")):
            engine.start_container.side_effect = DockerEngineStartNotDispatched
            self.backend.submit("historical", request)
            engine.create_container.assert_not_called()
        self.assertEqual(self.intent_rows(), [])
        self.assertEqual(self.intent_rows("create_reconciled"), [])

    def test_native_connection_failure_recovers_original_created_container(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        container = "a" * 64
        created = {**self.native("created"), "Id": container, "Config": {"Labels": {"example": "a" * 1024}}}
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect", return_value=created), \
                patch.object(self.backend, "_command", return_value=ProcessOutput(0, b"", b"", 0)) as command, \
                patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = self.native_create_response(self.backend, "native-recover", container)
            engine.start_container.side_effect = DockerEngineStartNotDispatched
            state = self.backend.submit("native-recover", request)
            self.assertTrue(state["uncertainty"])
            self.assertEqual(state["backend_execution_id"], container)
            command.assert_not_called()
            saved = self.backend.journal.read("native-recover")
            self.assertEqual(saved["phase"], "created")

        reopened = self.native_backend()

        def post(identity, *, before_dispatch):
            self.assertEqual(identity, container)
            self.assertEqual(reopened.journal.read("native-recover")["phase"], "created")
            self.assertTrue(before_dispatch())
            self.assertEqual(reopened.journal.read("native-recover")["phase"], "start_intent")
            return 204

        running = {**created, "State": {"Status": "running"}}
        with patch.object(reopened, "_connect"), patch.object(reopened, "_inspect", side_effect=[created, running]), \
                patch.object(reopened, "_command") as command, patch.object(reopened, "_engine_reader") as engine:
            engine.start_container.side_effect = post
            self.assertEqual(reopened.submit("native-recover", request)["status"], "running")
            command.assert_not_called()
            engine.start_container.assert_called_once()
        self.assertEqual(reopened.journal.read("native-recover")["stage"], saved["stage"])
        with reopened.journal.database() as db:
            receipts = [json.loads(row[0]) for row in db.execute("SELECT value FROM evidence WHERE kind='start_receipt'")]
            inspections = db.execute("SELECT DISTINCT typeof(value) FROM evidence WHERE kind='inspection'").fetchall()
        self.assertEqual(receipts, [{"container_id": container, "http_status": 204, "transport": "docker_engine"}])
        self.assertEqual([row[0] for row in inspections], ["blob"])

    def test_native_post_disconnect_keeps_original_intent_across_reopen(self):
        self.backend = self.native_backend()
        request = self.prepared()["request"]
        created = {**self.native("created"), "Id": "b" * 64}

        def post(identity, *, before_dispatch):
            self.assertEqual(identity, created["Id"])
            self.assertTrue(before_dispatch())
            raise DockerEngineStartUnconfirmed

        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect", return_value=created), \
                patch.object(self.backend, "_command", return_value=ProcessOutput(0, b"", b"", 0)), \
                patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = self.native_create_response(
                self.backend, "native-unknown", created["Id"])
            engine.start_container.side_effect = post
            self.assertTrue(self.backend.submit("native-unknown", request)["uncertainty"])
        self.assertEqual(self.backend.journal.read("native-unknown")["phase"], "start_intent")

        reopened = self.native_backend()
        with patch.object(reopened, "_connect"), patch.object(reopened, "_inspect", return_value=created), \
                patch.object(reopened, "_command") as command, patch.object(reopened, "_engine_reader") as engine:
            for result in (reopened.inspect("native-unknown"), reopened.submit("native-unknown", request)):
                self.assertTrue(result["uncertainty"])
                self.assertEqual(result["backend_execution_id"], created["Id"])
            command.assert_not_called()
            engine.start_container.assert_not_called()

    def test_native_start_gate_rechecks_deadline_after_authentication(self):
        self.backend = self.native_backend()
        request = self.deadline_request()
        created = {**self.native("created"), "Id": "c" * 64}
        now = 95

        def authenticate(identity, *, before_dispatch):
            nonlocal now
            self.assertEqual(identity, created["Id"])
            now = 100
            self.assertFalse(before_dispatch())

        with patch("optpilot.docker_execution_backend.time", side_effect=lambda: now), \
                patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect", return_value=created), \
                patch.object(self.backend, "_command", return_value=ProcessOutput(0, b"", b"", 0)) as command, \
                patch.object(self.backend, "_engine_reader") as engine:
            engine.create_container.side_effect = self.native_create_response(
                self.backend, "native-late", created["Id"])
            engine.start_container.side_effect = authenticate
            result = self.backend.submit("native-late", request)
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["native"]["prevented"], "start")
            command.assert_not_called()
        self.assertEqual(self.backend.journal.read("native-late")["phase"], "deadline_rejected")

    def test_binding_and_identity_are_fixed_on_reopen(self):
        self.assertEqual(self.open().backend_id, self.backend.backend_id)
        with self.assertRaises(SubmissionConflict):
            self.open(timeout_seconds=5)
        binding = self.backend.binding(self.store)
        self.assertEqual(binding, self.backend.binding(self.store))
        self.assertEqual(binding["config"], self.backend.config)
        self.assertEqual(binding["adapter"]["command"][-2:], ["-m", "optpilot.docker_execution_backend"])

    def test_index_migration_retains_original_jobs_and_rejects_ambiguous_native_id(self):
        request = self.prepared()["request"]
        journal = self.backend.journal
        job = {"container_id": "original-native", "phase": "start_intent"}
        journal.admit("first", request, job)
        with sqlite3.connect(journal.path) as db:
            db.execute("DROP INDEX docker_jobs_by_container")
            db.execute("DELETE FROM _optpilot_migrations WHERE version=2")
            db.execute("PRAGMA user_version=1")

        with self.assertRaises(SubmissionConflict):
            self.open(timeout_seconds=5)
        with sqlite3.connect(journal.path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)

        reopened = self.open().journal
        self.assertEqual(reopened.identity, journal.identity)
        self.assertEqual(reopened.find("original-native"), "first")
        self.assertEqual(reopened.read("first"), {**job, "request": request})
        with reopened.database() as db:
            plan = db.execute("EXPLAIN QUERY PLAN SELECT submission FROM jobs WHERE json_extract(data,'$.container_id')=? LIMIT 2",
                              ("original-native",)).fetchall()
            self.assertTrue(any("docker_jobs_by_container" in row[3] for row in plan), plan)
        reopened.admit("second", request, job)
        with self.assertRaisesRegex(SubmissionConflict, "more than one submission"):
            reopened.find("original-native")

    def test_native_request_reuse_conflict_commits_original(self):
        request = self.prepared()["request"]
        with patch.object(self.backend, "_connect", side_effect=OSError):
            first = self.backend.submit("submission", request)
        self.assertTrue(first["uncertainty"])
        changed = {**request, "input": {**self.input, "stdin": 0}}
        with self.assertRaises(SubmissionConflict):
            self.backend.submit("submission", changed)
        self.assertEqual(self.backend.journal.read("submission")["request"], request)
        with sqlite3.connect(self.backend.journal.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence WHERE kind='conflict'").fetchone()[0], 1)

    def test_lost_create_does_not_repeat_create_or_start(self):
        request = self.prepared()["request"]
        calls = []

        def command(arguments, **kwargs):
            calls.append(arguments)
            raise TimeoutError()

        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_command", command):
            self.assertTrue(self.backend.submit("lost-create", request)["uncertainty"])
            self.assertTrue(self.backend.submit("lost-create", request)["uncertainty"])
        self.assertEqual(sum(arguments[:2] == ["container", "create"] for arguments in calls), 1)
        self.assertFalse(any(arguments[:2] == ["container", "start"] for arguments in calls))

    def test_stage_published_before_journal_commit_can_recover_exact_bytes(self):
        request = self.prepared()["request"]
        directory = self.backend._jobs / "interrupted"
        original = stage(directory, request, self.store, self.backend.worker)
        self.assertEqual(stage(directory, request, self.store, self.backend.worker), original)
        (directory / "runtime" / "request.json").chmod(0o644)
        (directory / "runtime" / "request.json").write_text("{}")
        with self.assertRaises(ValueError):
            stage(directory, request, self.store, self.backend.worker)

    def test_oversize_blob_is_not_read_and_ref_tamper_rejected(self):
        with sqlite3.connect(self.store / "experiments.sqlite3") as db:
            db.execute("INSERT INTO blobs VALUES (?,zeroblob(?))", ("blob:sha256:" + "0" * 64, 1024))
        with patch("optpilot._docker_execution_resources.MAX_RESOURCE_BYTES", 512):
            with self.assertRaisesRegex(ValueError, "budget"):
                capture(self.store, [{"class": "File", "ref": "blob:sha256:" + "0" * 64}])
        with self.assertRaisesRegex(ValueError, "digest"):
            capture(self.store, [{"class": "File", "ref": "blob:sha256:" + "0" * 64}])

    def test_remote_endpoint_rejected_before_any_docker_command(self):
        with patch.dict(os.environ, {"DOCKER_HOST": "tcp://example.invalid:2375"}), \
                patch.object(self.backend, "_command") as command:
            self.assertFalse(self.backend.prepare(self.input, [])["ready"])
            command.assert_not_called()

    def test_missing_journal_with_prior_locks_does_not_recreate_authority(self):
        request = self.prepared()["request"]
        with patch.object(self.backend, "_connect", side_effect=OSError):
            self.backend.submit("prior", request)
        self.backend.journal.path.unlink()
        with self.assertRaisesRegex(ValueError, "history is missing"):
            self.open()

    def test_lost_create_recovery_rechecks_captured_bytes_before_first_start(self):
        request = self.prepared()["request"]
        with patch.object(self.backend, "_connect"), \
                patch.object(self.backend, "_command", side_effect=TimeoutError):
            self.backend.submit("changed-stage", request)
        job = self.backend.journal.read("changed-stage")
        path = self.backend._jobs / job["name"] / "source" / "main.py"
        path.chmod(0o644)
        path.write_text("print('changed')")

        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect", return_value=self.native("created")), \
                patch.object(self.backend, "_command") as command:
            with self.assertRaisesRegex(SubmissionConflict, "changed before start"):
                self.backend.submit("changed-stage", request)
            command.assert_not_called()

    def terminal(self):
        request = self.prepared()["request"]
        with patch.object(self.backend, "_connect", side_effect=OSError):
            self.backend.submit("terminal", request)
        job = self.backend.journal.read("terminal")
        job.update(container_id="native", phase="start_intent",
                   status={"status": "succeeded", "uncertainty": False, "native": {}},
                   native={"Created": "2026-01-01T00:00:00Z", "State": {
                       "StartedAt": "2026-01-01T00:00:01Z", "FinishedAt": "2026-01-01T00:00:02Z"}})
        self.backend.journal.save("terminal", job)
        return job

    def test_result_pairs_fresh_exit_with_persisted_output_and_retains_recovery(self):
        job = self.terminal()
        running = self.native("running")
        running["Id"] = "native"
        running["Created"] = job["native"]["Created"]
        exited = {**running, "State": {**job["native"]["State"], "Status": "exited", "ExitCode": 0}}
        job["status"] = {"status": "running", "uncertainty": False, "native": {}}
        self.backend.journal.save("terminal", job)
        value = {"exit_code": 0, "stdout": "false\n", "stderr": "", "stdout_bytes": 6, "stderr_bytes": 0,
                 "stdout_truncated": False, "stderr_truncated": False, "timed_out": False,
                 "cancelled": False, "launch_error": None}
        raw = json.dumps({"value": value, "raw_stdout_base64": base64.b64encode(b"false\n").decode(),
                          "raw_stderr_base64": ""}).encode()
        with patch.object(self.backend, "_connect"), \
                patch.object(self.backend, "_inspect", side_effect=[running, exited, exited]) as inspect, \
                patch.object(self.backend, "_command", side_effect=[OSError(), ProcessOutput(0, raw, b"", 0)]) as command:
            with self.assertRaises(SubmissionConflict):
                self.backend._result_with_observation("terminal", "different")
            inspect.assert_not_called()
            pending, state = self.backend._result_with_observation("terminal", "native")
            self.assertEqual((pending["status"], state), ("pending", None))
            command.assert_not_called()
            pending, state = self.backend._result_with_observation("terminal", "native")
            self.assertEqual((pending["status"], state), ("pending", None))
            result, state = self.backend._result_with_observation("terminal", "native")
            self.assertEqual(result["value"], value)
            self.assertEqual(result["status"], "available")
            self.assertEqual((state["status"], state["backend_execution_id"], state["uncertainty"]),
                             ("succeeded", "native", False))
            self.assertEqual(inspect.call_count, 3)
            self.assertEqual([entry.args[0] for entry in command.call_args_list], [["container", "logs", "native"]] * 2)

        # Losing delivery of the fresh pair keeps the usual submit/results
        # recovery path. Reopening the journal does not create a new pair.
        reopened = self.open()
        with patch.object(reopened, "_connect"), patch.object(reopened, "_inspect", return_value=exited):
            self.assertEqual(reopened.submit("terminal", job["request"]), state)
        with patch.object(reopened, "_connect") as connect:
            self.assertEqual(reopened._result_with_observation("terminal", "native"), (result, None))
            self.assertEqual(reopened.results("native"), result)
            connect.assert_not_called()

    def test_transient_result_acquisition_preserves_pending_then_returns_original_output(self):
        job = self.terminal()
        value = {"exit_code": 0, "stdout": "null\n", "stderr": "", "stdout_bytes": 5, "stderr_bytes": 0,
                 "stdout_truncated": False, "stderr_truncated": False, "timed_out": False,
                 "cancelled": False, "launch_error": None}
        raw = json.dumps({"value": value, "raw_stdout_base64": base64.b64encode(b"null\n").decode(),
                          "raw_stderr_base64": ""}).encode()
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_observe", return_value=job["status"]):
            with patch.object(self.backend, "_command", side_effect=OSError):
                pending = self.backend.results("native")
            self.assertEqual(pending["status"], "pending")
            with patch.object(self.backend, "_command", return_value=ProcessOutput(0, raw, b"", 0)):
                result = self.backend.results("native")
            self.assertEqual(result["value"], value)
            self.assertEqual(result["status"], "available")

    def test_guardian_prefix_or_duplicate_envelope_is_not_parsed_as_valid_suffix(self):
        job = self.terminal()
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_observe", return_value=job["status"]):
            for raw in (b"lost prefix\n{}", b'{"value":{},"value":{}}'):
                with patch.object(self.backend, "_command", return_value=ProcessOutput(0, raw, b"", 0)):
                    self.assertEqual(self.backend.results("native")["status"], "incomplete")

    def test_valid_maximum_escaped_channels_fit_complete_guardian_envelope(self):
        self.backend = DockerExecutionBackend(self.root / "large-backend", resource_store=self.store,
                                              image_id=IMAGE, max_output_bytes=262144)
        job = self.terminal()
        data = b"\0" * 262144
        value = {"exit_code": 0, "stdout": data.decode(), "stderr": data.decode(),
                 "stdout_bytes": len(data), "stderr_bytes": len(data), "stdout_truncated": False,
                 "stderr_truncated": False, "timed_out": False, "cancelled": False, "launch_error": None}
        raw = json.dumps({"value": value, "raw_stdout_base64": base64.b64encode(data).decode(),
                          "raw_stderr_base64": base64.b64encode(data).decode()}).encode()
        self.assertGreater(len(raw), 2 * 1024 * 1024)
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_observe", return_value=job["status"]), \
                patch.object(self.backend, "_command", return_value=ProcessOutput(0, raw, b"", 0)):
            self.assertEqual(self.backend.results("native")["status"], "available")

    def test_frozen_binding_runs_its_real_backend_entrypoint(self):
        binding = self.backend.binding(self.store)
        source = materialize_resource(self.store, binding["adapter"]["source"], self.root / "frozen-backend")
        message = {"id": "open", "method": "open", "params": {
            "config": binding["config"], "credentials": binding["credentials"]}}
        process = subprocess.run(binding["adapter"]["command"], cwd=source,
                                 input=(json.dumps(message) + "\n").encode(), capture_output=True, timeout=15,
                                 env={"PATH": os.defpath, "HOME": str(Path.home()), "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertEqual(result["id"], "open")
        self.assertEqual(result["result"]["value"], self.backend.describe())

    def test_wall_usage_includes_confirmed_accepted_created_interval_not_cpu_time(self):
        job = self.terminal()
        usage = self.backend._usage(job)
        self.assertEqual(usage[0]["amount"], 2.0)  # Created=0, Started=1, Finished=2.
        self.assertEqual(usage[0]["meter"], "wall_time_seconds")
        self.assertEqual(self.backend._usage(job), usage)

    def test_native_create_error_receipt_survives_and_never_authorizes_resubmission(self):
        request = self.prepared()["request"]
        failure = ProcessOutput(125, b"", b"native create error", 19)
        with patch.object(self.backend, "_connect"), \
                patch.object(self.backend, "_command", return_value=failure) as command:
            self.backend.submit("create-error", request)
            self.backend.submit("create-error", request)
        self.assertEqual(sum(call.args[0][:2] == ["container", "create"] for call in command.call_args_list), 1)
        with sqlite3.connect(self.backend.journal.path) as db:
            receipt = json.loads(db.execute("SELECT value FROM evidence WHERE kind='create_receipt'").fetchone()[0])
        self.assertEqual(base64.b64decode(receipt["stderr_base64"]), failure.stderr)
        self.assertEqual(self.backend.journal.read("create-error")["phase"], "create_intent")


if __name__ == "__main__":
    unittest.main()
