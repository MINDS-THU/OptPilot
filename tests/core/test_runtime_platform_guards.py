"""Unavailable local runtime capabilities fail before creating runtime state."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from optpilot.adapter_runtime import AdapterRuntime
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot._docker_execution_journal import Journal
from optpilot.function_runtime import FunctionRuntimeUnavailable, resolve_function_runtime


class RuntimePlatformGuardsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "must-not-create"

    def test_function_without_locking_does_not_prepare_or_create_store(self):
        backend = Mock()
        with patch("optpilot.function_runtime.fcntl", None):
            with self.assertRaisesRegex(FunctionRuntimeUnavailable, "POSIX"):
                resolve_function_runtime(self.path, "run", owner_version="version", function_pointer="/spec/permissions",
                                         input=None, backend=backend)
        self.assertEqual(backend.mock_calls, [])
        self.assertFalse(self.path.exists())

    def test_transport_without_posix_does_not_touch_descriptors_or_store(self):
        writer, reader = Mock(), Mock()
        with patch("optpilot.adapter_runtime.os.name", "nt"):
            with self.assertRaisesRegex(NotImplementedError, "POSIX"):
                AdapterRuntime(self.path, environment_version="environment", provider_id="provider", deployment={},
                               methods={}, writer=writer, reader=reader)
        self.assertEqual(writer.mock_calls + reader.mock_calls, [])
        self.assertFalse(self.path.exists())

    def test_backend_without_posix_does_not_create_provider_state(self):
        with patch("optpilot.docker_execution_backend.os.name", "nt"):
            with self.assertRaisesRegex(NotImplementedError, "POSIX"):
                DockerExecutionBackend(self.path, resource_store=self.root / "store", image_id="sha256:" + "0" * 64)
        self.assertFalse(self.path.exists())

    def test_provider_without_locking_does_not_create_authority(self):
        with patch("optpilot._docker_execution_journal.fcntl", None):
            with self.assertRaisesRegex(NotImplementedError, "POSIX"):
                Journal(self.path, {})
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
