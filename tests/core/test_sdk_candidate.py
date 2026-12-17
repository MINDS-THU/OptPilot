"""Program-side stable identity and strict duplex framing without a fake host."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from optpilot.sdk.candidate import CandidateProtocolError, Channel
from optpilot.sdk.candidate_protocol import encode_candidate_envelope


START = {"message_id": "start", "sequence": 1,
         "payload": {"type": "program_started", "program_run_id": "program", "role": "candidate", "options": None}}
OBSERVATION = {"message_id": "observation", "sequence": 3,
               "payload": {"type": "observation", "measurement_id": "m", "decision": "d", "observation_id": "o",
                           "phase": "initial", "available": True, "data": 0}}


def inputs(*values):
    return io.BytesIO(b"".join(encode_candidate_envelope(value, direction="outbound") + b"\n" for value in values))


class CandidateSDKTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "channel.sqlite3"

    def channel(self, **kwargs):
        return Channel(self.path, stdin=kwargs.pop("stdin", inputs(START)), stdout=kwargs.pop("stdout", io.BytesIO()), **kwargs)

    def test_input_commits_before_application_and_exact_replay_is_deduplicated(self):
        channel = self.channel(stdin=inputs(START, START, OBSERVATION, OBSERVATION))
        self.assertEqual(channel.receive(), START)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)
        self.assertEqual(channel.receive(), OBSERVATION)  # Permission-filtered replay may omit sequence 2.
        self.assertIsNone(channel.receive())
        reopened = self.channel(stdin=inputs(START, OBSERVATION))
        self.assertIsNone(reopened.receive())
        self.assertEqual(reopened.received(), [START, OBSERVATION])

    def test_replayed_identity_or_sequence_cannot_change_content(self):
        channel = self.channel()
        channel.receive()
        for bad in ({**START, "message_id": "other"}, {**START, "payload": {**START["payload"], "options": 0}}):
            with self.subTest(bad=bad):
                reopened = self.channel(stdin=inputs(bad))
                with self.assertRaises(CandidateProtocolError):
                    reopened.receive()
                self.assertEqual(reopened.received(), [START])

    def test_authorized_replay_can_deliver_an_older_previously_withheld_input(self):
        earlier = {**OBSERVATION, "message_id": "earlier", "sequence": 2,
                   "payload": {**OBSERVATION["payload"], "observation_id": "earlier"}}
        channel = self.channel(stdin=inputs(START, OBSERVATION, earlier, earlier))
        self.assertEqual(channel.receive(), START)
        self.assertEqual(channel.receive(), OBSERVATION)
        self.assertEqual(channel.receive(), earlier)
        self.assertIsNone(channel.receive())
        self.assertEqual(channel.received(), [START, earlier, OBSERVATION])

    def test_send_commits_identity_before_lost_write_and_reopen_replays_same_sequence(self):
        class LostOutput:
            def write(self, data):
                raise BrokenPipeError("lost after persistence")

        channel = self.channel(stdout=LostOutput())
        payload = {"type": "query_call", "query_id": "query", "call_id": "call"}
        with self.assertRaises(BrokenPipeError):
            channel.send(payload, message_id="original")
        output = io.BytesIO()
        reopened = self.channel(stdout=output)
        sent = reopened.send(payload, message_id="original")
        self.assertEqual(sent["sequence"], 1)
        self.assertEqual(reopened.resend("original"), sent)
        self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()], [sent, sent])
        with self.assertRaises(CandidateProtocolError):
            reopened.send({**payload, "call_id": "other"}, message_id="original")

    def test_concurrent_send_has_one_sequence_per_original_id_and_whole_lines(self):
        output = io.BytesIO()
        channel = self.channel(stdout=output)

        def send(index):
            return channel.send({"type": "resume", "after_sequence": index}, message_id="message-" + str(index))

        with ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(send, range(20)))
        self.assertEqual({item["sequence"] for item in values}, set(range(1, 21)))
        self.assertEqual(len(output.getvalue().splitlines()), 20)
        self.assertEqual([json.loads(line)["sequence"] for line in output.getvalue().splitlines()], list(range(1, 21)))

    def test_partial_writes_preserve_one_complete_envelope(self):
        class Partial(io.BytesIO):
            def write(self, data):
                return super().write(data[:3])

        output = Partial()
        sent = self.channel(stdout=output).send({"type": "resume", "after_sequence": 0}, message_id="resume")
        self.assertEqual(json.loads(output.getvalue()), sent)

    def test_bad_first_input_partial_frame_duplicate_keys_and_nonfinite_fail_before_admission(self):
        for wire in (inputs(OBSERVATION).getvalue(), b'{"message_id":"x","message_id":"y"}\n', b'{"x":NaN}\n', b'{'):
            with self.subTest(wire=wire):
                channel = self.channel(stdin=io.BytesIO(wire))
                with self.assertRaises(CandidateProtocolError):
                    channel.receive()
                self.assertEqual(channel.received(), [])

    def test_fixed_capacity_prevents_more_writes_but_allows_original_retry(self):
        output = io.BytesIO()
        channel = self.channel(stdout=output, max_messages=1)
        first = channel.send({"type": "resume", "after_sequence": 0}, message_id="one")
        with self.assertRaises(CandidateProtocolError):
            channel.send({"type": "resume", "after_sequence": 1}, message_id="two")
        self.assertEqual(channel.resend("one"), first)
        with self.assertRaises(CandidateProtocolError):
            self.channel(max_messages=2)
        self.assertEqual(len(output.getvalue().splitlines()), 2)


if __name__ == "__main__":
    unittest.main()
