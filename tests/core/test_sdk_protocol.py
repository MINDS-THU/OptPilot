"""Real Adapter process crashes, strict wire bounds and original-effect recovery."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from optpilot.sdk import Dispatcher, Method, ProtocolError, RequestJournal, serve
import optpilot.sdk.journal as journal_module
from optpilot.sdk.protocol import decode_json, encode_json, error_result


PARAMS = {"type": "object", "properties": {
    "connection_id": {"type": "string"}, "name": {"type": "string"}, "arguments": True},
    "required": ["connection_id", "name", "arguments"], "additionalProperties": False}


def request(identity="request-one", arguments=None):
    return {"id": identity, "method": "extension", "params": {
        "connection_id": "connection-one", "name": "snapshot", "arguments": arguments}}


PROCESS = r'''
import json, os, sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from optpilot.sdk import RequestJournal, Method, serve
from optpilot.sdk.protocol import error_result

root, mode = Path(sys.argv[1]), sys.argv[2]
journal = RequestJournal(root / "provider.sqlite3", provider_id="actual-fixture-provider",
                         binding={"implementation": "fixture-v1", "runtime": sys.executable})
def record(name):
    with (root / (name + ".log")).open("a") as stream:
        stream.write("called\n"); stream.flush(); os.fsync(stream.fileno())
def prepare(req):
    return {"native_id": "native-" + req["id"]}
def execute(req, intent):
    assert journal.read(req["id"])["phase"] == "dispatched"
    assert journal.read(req["id"])["intent"] == intent
    record("execute")
    if mode == "die_before_effect":
        os._exit(73)
    # This separate native database models a real durable external effect.
    with sqlite3.connect(root / "native.sqlite3") as db:
        db.execute("CREATE TABLE IF NOT EXISTS effects(native_id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO effects VALUES (?,?)", (intent["native_id"], json.dumps(req["params"])))
    if mode == "die_after_effect":
        os._exit(71)
    return {"outcome": "ok", "value": {"native_id": intent["native_id"], "observed": req["params"]}}
def reconcile(req, intent):
    record("reconcile")
    if not (root / "native.sqlite3").exists():
        return error_result("unconfirmed", "native_unknown", "Original effect is not confirmed.")
    with sqlite3.connect(root / "native.sqlite3") as db:
        row = db.execute("SELECT value FROM effects WHERE native_id=?", (intent["native_id"],)).fetchone()
    if row is None:
        return error_result("unconfirmed", "native_unknown", "Original effect is not confirmed.")
    return {"outcome": "ok", "value": {"native_id": intent["native_id"], "observed": json.loads(row[0])}}
method = Method.action(revision="fixture-v1", params_schema=True, value_schema={"type":"object"},
                       prepare=prepare, execute=execute, reconcile=reconcile)
class LostResponse:
    def write(self, _): os._exit(72)
    def flush(self): pass
raise SystemExit(serve(journal, {"extension": method}, stdout=LostResponse() if mode == "lose_response" else None))
'''


@unittest.skipIf(journal_module.fcntl is None, "SDK durable journal currently requires POSIX flock")
class ProtocolTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.journal = RequestJournal(self.root / "requests.sqlite3", provider_id="adapter",
                                      binding={"implementation": "frozen-v1"})

    def read_method(self, callback, **kwargs):
        return Method.read(revision=kwargs.pop("revision", "v1"), params_schema=PARAMS,
                           value_schema=kwargs.pop("value_schema", True), read=callback, **kwargs)

    def action(self, execute, reconcile, prepare=None, **kwargs):
        return Method.action(revision=kwargs.pop("revision", "v1"), params_schema=PARAMS,
            value_schema=kwargs.pop("value_schema", True),
            prepare=prepare or (lambda req: {"native_id": req["id"]}), execute=execute, reconcile=reconcile, **kwargs)

    def dispatcher(self, method, **kwargs):
        return Dispatcher(self.journal, {"extension": method}, **kwargs)

    def run_server(self, data, method, **kwargs):
        output, diagnostics = io.BytesIO(), io.BytesIO()
        code = serve(self.journal, {"extension": method}, stdin=io.BytesIO(data), stdout=output,
                     stderr=diagnostics, **kwargs)
        return code, output.getvalue(), diagnostics.getvalue()

    def child(self, mode, payload):
        script = self.root / "adapter.py"
        script.write_text(PROCESS)
        source = Path(__file__).resolve().parents[2] / "src"
        return subprocess.run([sys.executable, str(script), str(self.root), mode, str(source)],
            input=encode_json(payload) + b"\n", capture_output=True, timeout=15, cwd=self.root)

    def invocations(self, name):
        path = self.root / (name + ".log")
        return len(path.read_text().splitlines()) if path.exists() else 0

    def test_real_crash_after_effect_reconciles_original_once(self):
        first = self.child("die_after_effect", request(arguments={"value": 7}))
        self.assertEqual(first.returncode, 71, first.stderr)
        self.assertEqual(first.stdout, b"")
        second = self.child("normal", request(arguments={"value": 7}))
        self.assertEqual(second.returncode, 0, second.stderr)
        result = decode_json(second.stdout)
        self.assertEqual(result["value"]["observed"]["arguments"], {"value": 7})
        third = self.child("normal", request(arguments={"value": 7}))
        self.assertEqual(third.stdout, second.stdout)
        self.assertEqual(self.invocations("execute"), 1)
        self.assertEqual(self.invocations("reconcile"), 1)
        with sqlite3.connect(self.root / "native.sqlite3") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM effects").fetchone()[0], 1)

    def test_real_response_loss_replays_saved_terminal_without_reconciling(self):
        first = self.child("lose_response", request(arguments=None))
        self.assertEqual(first.returncode, 72, first.stderr)
        second = self.child("normal", request(arguments=None))
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(decode_json(second.stdout)["outcome"], "ok")
        self.assertEqual(self.invocations("execute"), 1)
        self.assertEqual(self.invocations("reconcile"), 0)

    def test_two_real_processes_attach_to_one_native_effect(self):
        # Write the shared entrypoint first; concurrent process startup must also
        # safely initialize/open the provider database and request lock directory.
        script = self.root / "adapter.py"
        script.write_text(PROCESS)
        source = Path(__file__).resolve().parents[2] / "src"

        def run(_):
            return subprocess.run([sys.executable, str(script), str(self.root), "normal", str(source)],
                input=encode_json(request()) + b"\n", capture_output=True, timeout=15, cwd=self.root)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, range(2)))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(decode_json(result.stdout)["outcome"], "ok")
        self.assertEqual(results[0].stdout, results[1].stdout)
        self.assertEqual(self.invocations("execute"), 1)
        self.assertEqual(self.invocations("reconcile"), 0)

    def test_real_crash_before_effect_stays_unknown_without_blind_retry(self):
        self.assertEqual(self.child("die_before_effect", request()).returncode, 73)
        for _ in range(2):
            result = self.child("normal", request())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(decode_json(result.stdout)["outcome"], "unconfirmed")
        self.assertEqual(self.invocations("execute"), 1)
        self.assertEqual(self.invocations("reconcile"), 2)
        self.assertFalse((self.root / "native.sqlite3").exists())

    def test_action_intent_commits_before_effect_and_errors_require_reconcile(self):
        calls = []

        def execute(req, intent):
            self.assertEqual(self.journal.read(req["id"])["intent"], intent)
            self.assertEqual(self.journal.read(req["id"])["phase"], "dispatched")
            calls.append("execute")
            raise RuntimeError("private credential must not escape")

        def reconcile(req, intent):
            calls.append("reconcile")
            return {"outcome": "ok", "value": None}

        dispatch = self.dispatcher(self.action(execute, reconcile))
        first = dispatch.dispatch(request())
        self.assertEqual(first["outcome"], "unconfirmed")
        self.assertNotIn("credential", json.dumps(first))
        second = dispatch.dispatch(request())
        self.assertIsNone(second["value"])
        self.assertEqual(dispatch.dispatch(request()), second)
        self.assertEqual(calls, ["execute", "reconcile"])

    def test_prepared_but_not_dispatched_intent_can_execute_once_after_restart(self):
        native = {"native_id": "original-prepared-native"}
        calls = []

        def execute(req, intent):
            calls.append(intent)
            return {"outcome": "ok", "value": intent}

        method = self.action(execute, lambda *_: self.fail("not dispatched previously"),
                             prepare=lambda _: self.fail("persisted preparation must be reused"))
        with self.journal.claim(request(), method.contract()) as entry:
            entry.save_intent(native)
        reopened = RequestJournal(self.journal.path, provider_id="adapter", binding={"implementation": "frozen-v1"})
        dispatch = Dispatcher(reopened, {"extension": method})
        self.assertEqual(dispatch.dispatch(request())["value"], native)
        self.assertEqual(dispatch.dispatch(request())["value"], native)
        self.assertEqual(calls, [native])

    def test_pure_preparation_failure_freezes_rejection_without_dispatch(self):
        def prepare(_):
            raise ValueError("secret configuration")

        method = self.action(lambda *_: self.fail("no effect permitted"),
                             lambda *_: self.fail("no reconciliation needed"), prepare=prepare)
        dispatch = self.dispatcher(method)
        result = dispatch.dispatch(request())
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(result, dispatch.dispatch(request()))
        self.assertNotIn("secret", json.dumps(result))
        self.assertIsNone(self.journal.read("request-one")["intent"])

    def test_method_params_and_return_schema_checked_with_no_effect_on_rejection(self):
        calls = []
        method = self.action(lambda *_: calls.append("execute") or {"outcome": "ok", "value": "bad"},
                             lambda *_: {"outcome": "ok", "value": 3}, value_schema={"type": "number"})
        dispatch = self.dispatcher(method)
        bad = request("bad")
        bad["params"]["unexpected"] = True
        self.assertEqual(dispatch.dispatch(bad)["outcome"], "rejected")
        self.assertEqual(calls, [])
        self.assertEqual(dispatch.dispatch(request())["outcome"], "unconfirmed")
        self.assertEqual(dispatch.dispatch(request())["value"], 3)
        self.assertEqual(calls, ["execute"])

    def test_changed_id_content_or_contract_rejects_without_handler(self):
        calls = []
        method = self.read_method(lambda req: calls.append(req) or {"outcome": "ok", "value": 1})
        self.dispatcher(method).dispatch(request())
        for dispatch, attempt in (
            (self.dispatcher(method), request(arguments="changed")),
            (self.dispatcher(self.read_method(lambda _: self.fail("must not run"), revision="v2")), request()),
            (self.dispatcher(self.read_method(lambda _: self.fail("must not run"), value_schema=False)), request()),
        ):
            self.assertEqual(dispatch.dispatch(attempt)["error"]["code"], "identity_conflict")
        self.assertEqual(len(calls), 1)

    def test_concurrent_exact_action_runs_once(self):
        calls = []

        def execute(*_):
            calls.append(1)
            time.sleep(0.03)
            return {"outcome": "ok", "value": 0}

        dispatch = self.dispatcher(self.action(execute, lambda *_: self.fail("terminal should replay")))
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: dispatch.dispatch(request()), range(6)))
        self.assertEqual(calls, [1])
        self.assertTrue(all(result == results[0] for result in results))

    def test_unique_ids_complete_out_of_order_and_stdout_is_only_wire(self):
        ready = threading.Event()

        def read(req):
            print("handler diagnostic")
            if req["id"] == "slow":
                self.assertTrue(ready.wait(3))
                time.sleep(0.04)
            else:
                ready.set()
            return {"outcome": "ok", "value": req["id"]}

        data = b"".join(encode_json(request(name)) + b"\n" for name in ("slow", "fast"))
        code, output, diagnostics = self.run_server(data, self.read_method(read), workers=2)
        self.assertEqual(code, 0)
        self.assertEqual([decode_json(line)["id"] for line in output.splitlines()], ["fast", "slow"])
        self.assertIn(b"handler diagnostic", diagnostics)

    def test_strict_wire_rejects_duplicates_nonfinite_unknown_keys_and_truncation(self):
        method = self.read_method(lambda _: self.fail("malformed input must not dispatch"))
        for data in (
            b'{"id":"a","id":"b","method":"describe","params":null}\n',
            b'{"id":"a","method":"describe","params":NaN}\n',
            b'{"id":"a","method":"describe","params":1e999}\n',
            b'{"id":"a","method":"describe","params":null,"extra":true}\n',
            b'{"id":"a","method":"describe","params":{"nested":1,"nested":2}}\n',
            b'{"id":"a","method":"describe","params":null}',
            b'\xff\n',
        ):
            with self.subTest(data=data):
                code, output, _ = self.run_server(data, method)
                self.assertEqual(code, 2)
                self.assertEqual(output, b"")

    def test_line_result_and_diagnostic_limits_are_enforced(self):
        method = self.read_method(lambda _: {"outcome": "ok", "value": "x" * 2000})
        code, output, _ = self.run_server(encode_json(request()) + b"\n", method, max_line_bytes=300)
        self.assertEqual(code, 0)
        self.assertLessEqual(len(output), 300)
        self.assertEqual(decode_json(output)["outcome"], "unconfirmed")
        self.assertIsNone(self.journal.read("request-one")["terminal"])
        code, output, _ = self.run_server(b"x" * 301 + b"\n", method, max_line_bytes=300)
        self.assertEqual((code, output), (2, b""))

        def noisy(_):
            print("secret diagnostics" * 1000)
            print("also diagnostic", file=sys.stderr)
            return {"outcome": "ok", "value": None}

        code, output, diagnostics = self.run_server(encode_json(request("noisy")) + b"\n",
            self.read_method(noisy), max_stderr_bytes=80)
        self.assertEqual(code, 0)
        self.assertEqual(len(diagnostics), 80)
        self.assertEqual(decode_json(output)["outcome"], "ok")
        self.assertNotIn(b"secret", output)

    def test_id_must_leave_room_for_error_before_dispatch(self):
        dispatch = Dispatcher(self.journal, {"describe": Method.read(revision="v1",
            params_schema={"type": "null"}, value_schema=True, read=lambda _: self.fail("must not run"))},
            max_line_bytes=300)
        payload = {"id": "x" * 230, "method": "describe", "params": None}
        self.assertLess(len(encode_json(payload)), 300)
        with self.assertRaises(ProtocolError):
            dispatch.dispatch(payload)
        self.assertIsNone(self.journal.read(payload["id"]))

    def test_full_method_result_shape_and_optional_value_schema(self):
        invalid = [
            {"outcome": "ok"}, {"outcome": "ok", "value": None, "extra": True},
            {"outcome": "ok", "value": None, "error": {}},
            {"outcome": "failed", "error": {"code": "x", "message": ""}},
            {"outcome": "ok", "value": float("inf")},
            {**error_result("unconfirmed", "unknown", ""), "value": "wrong schema"},
        ]
        for index, value in enumerate(invalid):
            method = self.read_method(lambda _, value=value: value, value_schema={"type": "null"})
            self.assertEqual(self.dispatcher(method).dispatch(request(str(index)))["outcome"], "unconfirmed")

    def test_read_retry_and_terminal_queries_have_distinct_request_ids(self):
        values = iter([error_result("unconfirmed", "temporarily_missing", ""),
                       {"outcome": "ok", "value": 1}, {"outcome": "ok", "value": 2}])
        dispatch = self.dispatcher(self.read_method(lambda _: next(values)))
        self.assertEqual(dispatch.dispatch(request())["outcome"], "unconfirmed")
        self.assertEqual(dispatch.dispatch(request())["value"], 1)
        self.assertEqual(dispatch.dispatch(request())["value"], 1)
        self.assertEqual(dispatch.dispatch(request("current"))["value"], 2)

    def test_schema_contract_is_offline_and_requires_explicit_action_recovery(self):
        for schema in ({"type": "invalid"}, {"$schema": "http://json-schema.org/draft-07/schema#"},
                       {"$ref": "https://invalid.example/private-schema"}):
            with self.assertRaises(ValueError):
                self.read_method(lambda _: None, value_schema=schema)
        local = {"$defs": {"number": {"type": "number"}}, "$ref": "#/$defs/number"}
        original = self.read_method(lambda _: {"outcome": "ok", "value": 2}, value_schema=local)
        local["$defs"]["number"]["type"] = "string"
        self.assertEqual(self.dispatcher(original).dispatch(request())["value"], 2)
        with self.assertRaises(ValueError):
            self.action(lambda *_: None, None)
        for option in ({"workers": True}, {"max_in_flight": 0}, {"max_line_bytes": -1},
                       {"max_stderr_bytes": False}):
            with self.assertRaises(ValueError):
                self.run_server(b"", original, **option)
        small = RequestJournal(self.root / "small.sqlite3", provider_id="small", binding={}, max_bytes=256)
        with self.assertRaisesRegex(ValueError, "journal byte limit"):
            Dispatcher(small, {"extension": original})


if __name__ == "__main__":
    unittest.main()
