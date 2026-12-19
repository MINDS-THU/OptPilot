"""Offline failure-path checks for native qualification supervision/cleanup."""
from contextlib import contextmanager
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import _simcraft_shared_native_guard as guard


IDENTITY = 'a'*64


def terminal():
    return {'Id':IDENTITY,'State':{'Status':'exited','Pid':0,'Running':False,'Paused':False,'Restarting':False,
        'FinishedAt':'2026-12-12T00:00:00Z','StartedAt':'2026-12-11T00:00:00Z','ExitCode':0,'Dead':False}}


def running():
    value = terminal()
    value['State'].update(Status='running',Pid=12,Running=True,FinishedAt='0001-01-01T00:00:00Z')
    return value


class Fixture:
    def __init__(self, native=None):
        self.locked = False
        self.commands = []
        self.native = deepcopy(native or terminal())
        result = {'exit_code':0,'protocol_error':None,'cancelled':False}
        guardian = {'status':'succeeded','uncertainty':False,'sandbox_empty':True,'ended_at':10,
                    'cancel_requested':False,'result':result}
        self.job = {'container_id':IDENTITY,'request':{},'status':{'status':'succeeded','uncertainty':False,
            'backend_execution_id':IDENTITY,'native':{'guardian':guardian}},'result':{'status':'available','value':result}}
        self.backend = SimpleNamespace(journal=SimpleNamespace(lock=self.lock,read=lambda submission:deepcopy(self.job)),
            _inspect=lambda identity,request:self.inspect(),_inspect_container=lambda job:self.inspect(),
            _rpc=lambda job,method:deepcopy(self.job['status']['native']['guardian']))
        self.authority = SimpleNamespace(check=self.check,command=self.command,expected={'fixed':'authority'})
        self.item, self.saved = {}, []

    @contextmanager
    def lock(self, submission):
        if self.locked:
            raise AssertionError('nested submission lock')
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def check(self):
        if not self.locked:
            raise AssertionError('authority check outside original submission lock')

    def inspect(self):
        self.check()
        return deepcopy(self.native)

    def command(self,args):
        self.check()
        self.commands.append(args)
        if args[:2] == ['container','stop']:
            self.native = terminal()
            self.native['State']['ExitCode'] = 137
        if args[:2] == ['container','inspect']:
            output = b'' if args[2:4] == ['--format','{{.Id}}'] else b'[]\n'
            return SimpleNamespace(returncode=1,stdout=output,stderr=('Error: No such container: '+IDENTITY).encode())
        return SimpleNamespace(returncode=0,stdout=(IDENTITY+'\n').encode(),stderr=b'')

    def clean(self,kind='functions',core=None):
        guard.clean_submission(self.backend,kind,'original-submission',self.authority,self.item,
            lambda:self.saved.append(deepcopy(self.item)),core or (lambda:deepcopy(self.job['status'])),require_success=True)


class NativeCleanupGuardTests(unittest.TestCase):
    def test_terminal_exact_id_removed_under_original_submission_lock(self):
        fixture = Fixture()
        fixture.clean()
        self.assertEqual(fixture.commands,[['container','rm',IDENTITY],['container','inspect','--format','{{.Id}}',IDENTITY]])
        self.assertTrue(fixture.item['confirmed_absent'])
        self.assertFalse(fixture.locked)

    def test_live_function_is_retained_without_remove(self):
        fixture = Fixture(running())
        with self.assertRaisesRegex(ValueError,'not confirmed terminal'):
            fixture.clean()
        self.assertEqual(fixture.commands,[])
        self.assertNotIn('confirmed_absent',fixture.item)

    def test_authority_drift_blocks_any_native_mutation(self):
        fixture = Fixture()
        fixture.authority.check = lambda:(_ for _ in ()).throw(ValueError('authority drift'))
        with self.assertRaisesRegex(ValueError,'authority drift'):
            fixture.clean()
        self.assertEqual(fixture.commands,[])

    def test_function_core_mismatch_blocks_terminal_container_removal(self):
        fixture = Fixture()
        with self.assertRaisesRegex(ValueError,'confirmed terminal execution'):
            fixture.clean(core=lambda:{'status':'running'})
        self.assertEqual(fixture.commands,[])

    def test_uncertain_function_blocks_terminal_container_removal(self):
        fixture = Fixture()
        fixture.job['status']['uncertainty'] = True
        with self.assertRaisesRegex(ValueError,'confirmed terminal execution'):
            fixture.clean()
        self.assertEqual(fixture.commands,[])

    def test_failed_function_cannot_satisfy_success_cleanup(self):
        fixture = Fixture()
        fixture.job['status']['status'] = 'failed'
        with self.assertRaisesRegex(ValueError,'confirmed terminal execution'):
            fixture.clean()
        self.assertEqual(fixture.commands,[])

    def test_guardian_core_mismatch_blocks_stop_and_remove(self):
        fixture = Fixture(running())
        with self.assertRaisesRegex(ValueError,'Core and provider'):
            fixture.clean('candidate',lambda:{'status':'running'})
        self.assertEqual(fixture.commands,[])

    def test_guardian_nonempty_sandbox_blocks_stop_and_remove(self):
        fixture = Fixture(running())
        fixture.job['status']['native']['guardian']['sandbox_empty'] = False
        with self.assertRaisesRegex(ValueError,'empty-sandbox'):
            fixture.clean('candidate')
        self.assertEqual(fixture.commands,[])

    def test_live_rpc_disagreement_blocks_stop_and_remove(self):
        fixture = Fixture(running())
        fixture.backend._rpc = lambda job,method:{'status':'running'}
        with self.assertRaisesRegex(ValueError,'terminal wait'):
            fixture.clean('candidate')
        self.assertEqual(fixture.commands,[])

    def test_completed_guardian_stop_keeps_successful_child_result(self):
        fixture = Fixture(running())
        fixture.clean('candidate')
        self.assertEqual(fixture.commands,[['container','stop','--timeout','2',IDENTITY],
                                          ['container','rm',IDENTITY],['container','inspect','--format','{{.Id}}',IDENTITY]])
        self.assertEqual(fixture.item['guardian_native_exit_code'],137)
        self.assertEqual(fixture.item['candidate_child_result']['exit_code'],0)
        self.assertTrue(fixture.item['candidate_child_result_unchanged'])
        before_stop = next(row for row in fixture.saved if 'guardian_terminal_proof' in row)
        self.assertNotIn('guardian_stop',before_stop)
        self.assertEqual(before_stop['guardian_terminal_proof']['live_rpc'],fixture.job['status']['native']['guardian'])

    def test_inexact_absence_cannot_mark_removed_container_confirmed(self):
        fixture = Fixture()
        original = fixture.authority.command
        def command(args):
            if args[:2] == ['container','inspect']:
                return SimpleNamespace(returncode=1,stdout=b'',stderr=b'Cannot connect to Docker')
            return original(args)
        fixture.authority.command = command
        with self.assertRaisesRegex(ValueError,'confirm absence'):
            fixture.clean()
        self.assertNotIn('confirmed_absent',fixture.item)

    def test_formatted_absence_must_not_accept_json_array_stdout(self):
        fixture = Fixture()
        original = fixture.authority.command
        def command(args):
            if args[:2] == ['container','inspect']:
                return SimpleNamespace(returncode=1,stdout=b'[]\n',stderr=('Error: No such container: '+IDENTITY).encode())
            return original(args)
        fixture.authority.command = command
        with self.assertRaisesRegex(ValueError,'confirm absence'):
            fixture.clean()
        self.assertNotIn('confirmed_absent',fixture.item)

    def test_final_provider_label_inventory_must_be_empty(self):
        authority = SimpleNamespace(inventory=lambda label=None:{IDENTITY} if label else set(),
                                    check=lambda:None,expected={})
        with self.assertRaisesRegex(ValueError,'Provider-labeled'):
            guard.verify_final_inventory(authority,[],'optpilot.candidate=owner')


class ImageAuthorityTests(unittest.TestCase):
    def authority(self):
        return {'binding': {'endpoint': 'unix:///fixed.sock', 'daemon_id': 'fixed'},
                'engine': {'api_version': '1.41'}, 'socket': [1, 2],
                'image_id': 'sha256:' + IDENTITY,
                'image': {'Id': 'sha256:' + IDENTITY, 'Size': 42,
                          'Config': {'Cmd': ['python3']}, 'RootFS': {'Layers': ['layer']}}}

    def test_default_legacy_alias_presence_does_not_change_authority(self):
        original = self.authority()
        current = deepcopy(original)
        current['image'].update(Container='', ContainerConfig=None, VirtualSize=42)
        before = deepcopy(current)
        self.assertTrue(guard.same_docker_authority(original, current))
        self.assertTrue(guard.same_docker_authority(current, original))
        self.assertEqual(current, before)
        authority = object.__new__(guard.DockerAuthority)
        authority.expected = original
        authority.snapshot = lambda: current
        authority.check()

    def test_non_default_legacy_aliases_are_rejected(self):
        for key, value in [('Container', 'foreign'), ('ContainerConfig', {}),
                           ('VirtualSize', 41), ('VirtualSize', True)]:
            with self.subTest(key=key, value=value):
                current = self.authority()
                current['image'][key] = value
                with self.assertRaisesRegex(ValueError, 'Non-default legacy'):
                    guard.same_docker_authority(self.authority(), current)

    def test_other_image_fields_and_unknown_fields_remain_exact(self):
        for key in ['Id', 'Size', 'Config', 'RootFS', 'Unknown']:
            with self.subTest(key=key):
                current = self.authority()
                current['image'][key] = 'foreign'
                self.assertFalse(guard.same_docker_authority(self.authority(), current))

    def test_virtual_size_requires_actual_nonnegative_integer_size(self):
        for size in [None, True, -1]:
            with self.subTest(size=size):
                current = self.authority()
                current['image'].update(Size=size, VirtualSize=size)
                with self.assertRaisesRegex(ValueError, 'nonnegative integer Size'):
                    guard.same_docker_authority(self.authority(), current)
        current = self.authority()
        del current['image']['Size']
        current['image']['VirtualSize'] = None
        with self.assertRaisesRegex(ValueError, 'nonnegative integer Size'):
            guard.same_docker_authority(self.authority(), current)

    def test_non_image_authority_fields_remain_exact(self):
        for key in ['binding', 'engine', 'socket', 'image_id', 'Unknown']:
            with self.subTest(key=key):
                current = self.authority()
                current[key] = 'foreign'
                self.assertFalse(guard.same_docker_authority(self.authority(), current))


class SupervisionTests(unittest.TestCase):
    def test_running_record_failure_requests_cleanup_and_waits_original_child(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original_write = guard.write_json
            calls = []
            def write(path,value):
                if path.name == 'supervisor.json' and value['status'] == 'running':
                    raise OSError('synthetic running record failure')
                original_write(path,value)
            def wait(timeout):
                calls.append(timeout)
                self.assertTrue((root/'cancel.json').is_file())
                return 1
            process = SimpleNamespace(pid=12345,wait=wait)
            with patch.object(guard.subprocess,'Popen',return_value=process), patch.object(guard,'write_json',side_effect=write):
                with self.assertRaisesRegex(RuntimeError,'child exited 1') as caught:
                    guard.supervise(['fixture'],{},root,timeout=1,cleanup_timeout=2)
            self.assertIsInstance(caught.exception.__cause__,OSError)
            self.assertEqual(calls,[2])
            record = json.loads((root/'supervisor.json').read_bytes())
            self.assertEqual(record['status'],'failed')
            self.assertFalse(record['child_active'])
            self.assertEqual(record['pid'],12345)

    def test_cancel_json_failure_creates_cooperative_marker_and_waits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original_write = guard.write_json
            calls = []
            def write(path,value):
                if path.name == 'cancel.json':
                    raise OSError('synthetic JSON replace failure')
                original_write(path,value)
            def wait(timeout):
                calls.append(timeout)
                if len(calls) == 1:
                    raise subprocess.TimeoutExpired(['fixture'],timeout)
                self.assertTrue((root/'cancel.json').is_file())
                return 1
            with patch.object(guard.subprocess,'Popen',return_value=SimpleNamespace(pid=12345,wait=wait)), \
                    patch.object(guard,'write_json',side_effect=write):
                with self.assertRaisesRegex(RuntimeError,'child exited 1'):
                    guard.supervise(['fixture'],{},root,timeout=1,cleanup_timeout=2)
            record = json.loads((root/'supervisor.json').read_bytes())
            self.assertEqual(calls,[1,2])
            self.assertTrue(record['cancel_marker_written'])
            self.assertTrue(record['cancel_marker_fallback'])
            self.assertIn('synthetic JSON replace failure',record['cancel_record_error'])

    def test_cancel_marker_without_nofollow_flag_is_exclusive(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary)/'cancel.json'
            child = SimpleNamespace(pid=12345)
            record = {'cancel_reason':'test'}
            with patch.object(guard.os, 'O_NOFOLLOW', 0, create=True), \
                    patch.object(guard, 'write_json', side_effect=OSError('synthetic JSON replace failure')):
                guard.request_cleanup(marker, child, record)
                self.assertTrue(record['cancel_marker_fallback'])
                marker.write_bytes(b'previous cancellation')
                guard.request_cleanup(marker, child, record)
            self.assertTrue(record['cancel_marker_written'])
            self.assertEqual(marker.read_bytes(), b'previous cancellation')

    def test_repeated_primary_record_failure_uses_fallback_and_still_waits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original_write = guard.write_json
            def write(path,value):
                if path.name == 'supervisor.json' and value['status'] != 'starting':
                    raise OSError('synthetic primary record unavailable')
                original_write(path,value)
            calls = []
            process = SimpleNamespace(pid=12345,wait=lambda timeout:calls.append(timeout) or 1)
            with patch.object(guard.subprocess,'Popen',return_value=process), patch.object(guard,'write_json',side_effect=write):
                with self.assertRaisesRegex(RuntimeError,'child exited 1'):
                    guard.supervise(['fixture'],{},root,timeout=1,cleanup_timeout=2)
            record = json.loads((root/'supervisor-fallback.json').read_bytes())
            self.assertEqual(record['status'],'failed')
            self.assertFalse(record['child_active'])
            self.assertEqual(calls,[2])
            self.assertTrue(record['cancel_marker_written'])

    def test_existing_cancel_marker_stat_error_does_not_bypass_child_wait(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original_write = guard.write_json
            original_lstat = Path.lstat
            cancel = root/'cancel.json'
            cancel.write_text('{}')
            calls = []
            def write(path,value):
                if path == cancel:
                    raise OSError('synthetic cancel replacement failure')
                original_write(path,value)
            def lstat(path,*args,**kwargs):
                if path == cancel:
                    raise PermissionError('synthetic cancel marker stat failure')
                return original_lstat(path,*args,**kwargs)
            def wait(timeout):
                calls.append(timeout)
                if len(calls) == 1:
                    raise subprocess.TimeoutExpired(['fixture'],timeout)
                return 1
            with patch.object(guard.subprocess,'Popen',return_value=SimpleNamespace(pid=12345,wait=wait)), \
                    patch.object(guard,'write_json',side_effect=write), patch.object(Path,'lstat',lstat):
                with self.assertRaisesRegex(RuntimeError,'child exited 1'):
                    guard.supervise(['fixture'],{},root,timeout=1,cleanup_timeout=2)
            record = json.loads((root/'supervisor.json').read_bytes())
            self.assertEqual(calls,[1,2])
            self.assertFalse(record['cancel_marker_written'])
            self.assertIn('synthetic cancel marker stat failure',record['cancel_marker_error'])
            self.assertFalse(record['child_active'])

    def test_unexpected_wait_error_still_requests_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            calls = []
            def wait(timeout):
                calls.append(timeout)
                if len(calls) == 1:
                    raise OSError('synthetic wait failure')
                self.assertTrue((root/'cancel.json').exists())
                return 1
            with patch.object(guard.subprocess,'Popen',return_value=SimpleNamespace(pid=12345,wait=wait)):
                with self.assertRaisesRegex(RuntimeError,'child exited 1'):
                    guard.supervise(['fixture'],{},root,timeout=1,cleanup_timeout=2)
            self.assertEqual(calls,[1,2])
            self.assertFalse(json.loads((root/'supervisor.json').read_bytes())['child_active'])

    def test_cleanup_wait_timeout_rechecks_exit_before_reporting_live_child(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            process = SimpleNamespace(pid=12345,wait=lambda timeout:(_ for _ in ()).throw(subprocess.TimeoutExpired(['fixture'],timeout)),
                                      poll=lambda:1)
            with patch.object(guard.subprocess,'Popen',return_value=process):
                with self.assertRaisesRegex(RuntimeError,'child exited 1'):
                    guard.supervise(['fixture'],{},root,timeout=1,cleanup_timeout=2)
            record = json.loads((root/'supervisor.json').read_bytes())
            self.assertEqual(record['status'],'failed')
            self.assertFalse(record['child_active'])
            self.assertEqual(record['returncode'],1)

    def test_final_record_failure_cannot_report_passed_or_live_child(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original_write = guard.write_json
            def write(path,value):
                if value.get('status') == 'passed':
                    raise OSError('synthetic final record failure')
                original_write(path,value)
            process = SimpleNamespace(pid=12345,wait=lambda timeout:0)
            with patch.object(guard.subprocess,'Popen',return_value=process), patch.object(guard,'write_json',side_effect=write):
                with self.assertRaisesRegex(OSError,'final record failure'):
                    guard.supervise(['fixture'],{},root,timeout=1,cleanup_timeout=2)
            record = json.loads((root/'supervisor.json').read_bytes())
            self.assertEqual(record['status'],'failed')
            self.assertFalse(record['child_active'])
            self.assertFalse((root/'cancel.json').exists())

    def test_cancellation_during_cleanup_retains_successful_cleanup_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            cancel = Path(temporary)/'cancel.json'
            self.assertTrue(guard.may_remove_workspace(True,True,[],False,cancel))
            cancel.write_text('{}')
            self.assertFalse(guard.may_remove_workspace(True,True,[],False,cancel))

    def test_failed_report_or_partial_qualification_retains_evidence(self):
        self.assertFalse(guard.may_remove_workspace(True,False,[],False,None))

    def test_timeout_requests_cooperative_cleanup_without_kill(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            events = []
            class Process:
                pid = 12345
                def wait(self,timeout):
                    events.append(timeout)
                    if len(events) == 1:
                        raise subprocess.TimeoutExpired(['fixture'],timeout)
                    case = unittest.FunctionTestCase(lambda:guard.check_cancel(root/'cancel.json'))
                    case.addCleanup(lambda:(root/'cleanup-confirmed').write_text('cleanup ran'))
                    result = unittest.TextTestRunner(stream=io.StringIO()).run(case)
                    if result.wasSuccessful():
                        raise AssertionError('cancellation was not observed')
                    return 1
                def kill(self):
                    raise AssertionError('must not kill qualifier')
                def terminate(self):
                    raise AssertionError('must not terminate qualifier')
            with patch.object(guard.subprocess,'Popen',return_value=Process()) as popen:
                with self.assertRaisesRegex(RuntimeError,'child exited 1'):
                    guard.supervise(['fixture'],{},root,timeout=1,cleanup_timeout=2)
            self.assertEqual(events,[1,2])
            self.assertTrue((root/'cleanup-confirmed').is_file())
            record = json.loads((root/'supervisor.json').read_bytes())
            self.assertEqual(record['status'],'failed')
            self.assertFalse(record['automatic_kill'])
            self.assertEqual(popen.call_args.kwargs['env']['OPTPILOT_SHARED_NATIVE_CANCEL'],str(root/'cancel.json'))

    def test_pending_cleanup_keeps_supervising_original_child_until_exit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            calls, states = [], []
            original_write = guard.write_json
            def wait(timeout):
                calls.append(timeout)
                if len(calls) < 4:
                    raise subprocess.TimeoutExpired(['fixture'],timeout)
                return 1
            def write(path,value):
                if path.name == 'supervisor.json':
                    states.append(deepcopy(value))
                original_write(path,value)
            process = SimpleNamespace(pid=12345,wait=wait,poll=lambda:None)
            with patch.object(guard.subprocess,'Popen',return_value=process), patch.object(guard,'write_json',side_effect=write):
                with self.assertRaisesRegex(RuntimeError,'child exited 1'):
                    guard.supervise(['fixture'],{},root,timeout=1,cleanup_timeout=2,pending_interval=3)
            record = json.loads((root/'supervisor.json').read_bytes())
            self.assertEqual(calls,[1,2,3,3])
            pending = [state for state in states if state['status'] == 'cleanup_pending']
            self.assertEqual(len(pending),2)
            self.assertTrue(all(state['child_active'] for state in pending))
            self.assertEqual(record['status'],'failed')
            self.assertFalse(record['child_active'])
            self.assertTrue(record['cleanup_wait_budget_exhausted'])
            self.assertTrue(record['cleanup_completed_after_initial_wait'])
            self.assertEqual(record['cleanup_observations'],2)
            self.assertEqual(record['pid'],12345)
            self.assertTrue((root/'cancel.json').is_file())

    def test_interrupted_backoff_keeps_supervising_original_child(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            calls = []
            def wait(timeout):
                calls.append(timeout)
                if len(calls) <= 2:
                    raise subprocess.TimeoutExpired(['fixture'],timeout)
                if len(calls) == 3:
                    raise OSError('synthetic pending wait failure')
                return 1
            process = SimpleNamespace(pid=12345,wait=wait,poll=lambda:None)
            with patch.object(guard.subprocess,'Popen',return_value=process), \
                    patch.object(guard.time,'sleep',side_effect=KeyboardInterrupt('synthetic backoff interrupt')) as sleep:
                with self.assertRaisesRegex(RuntimeError,'child exited 1'):
                    guard.supervise(['fixture'],{},root,timeout=1,cleanup_timeout=2,pending_interval=3)
            record = json.loads((root/'supervisor.json').read_bytes())
            self.assertEqual(calls,[1,2,3,3])
            sleep.assert_called_once_with(3)
            self.assertEqual(record['status'],'failed')
            self.assertFalse(record['child_active'])
            self.assertEqual(record['pid'],12345)
            self.assertIn('synthetic backoff interrupt',record['last_cleanup_backoff_error'])


if __name__ == '__main__':
    unittest.main()
