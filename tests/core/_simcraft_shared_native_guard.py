"""Native qualification supervision and exact-ID cleanup guards.

Helpers are deliberately independent of Core and SimCraft so failure paths can
be tested without Docker, sockets, or starting a native qualification.
"""
from copy import deepcopy
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

FULL_ID = re.compile(r'[0-9a-f]{64}')
TERMINAL = {'succeeded', 'failed', 'cancelled', 'rejected'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def write_json(path, value):
    temporary = path.with_name(path.name+'.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def check_cancel(path):
    if path is not None and path.exists():
        raise InterruptedError('Qualification cancellation requested; entering native cleanup.')


def record_supervision_failure(root, record):
    """Evidence I/O failure must not bypass cancellation or child waiting."""
    try:
        write_json(root/'supervisor.json', record)
    except BaseException as error:
        record.setdefault('record_errors', []).append(f'{type(error).__name__}: {error}')
        try:
            write_json(root/'supervisor-fallback.json', record)
        except BaseException as fallback_error:
            record['fallback_record_error'] = f'{type(fallback_error).__name__}: {fallback_error}'
            try:
                print('Native supervisor evidence could not be saved: '+json.dumps(record), file=sys.stderr, flush=True)
            except BaseException:
                pass  # A broken diagnostic stream must not bypass child waiting.


def request_cleanup(cancel, process, record):
    try:
        write_json(cancel, {'reason':record['cancel_reason'],'pid':process.pid})
        record['cancel_marker_written'] = True
    except BaseException as error:
        record['cancel_record_error'] = f'{type(error).__name__}: {error}'
        try:
            # The child tests marker existence. If atomic JSON replacement
            # failed, an exclusive empty marker still requests the same cleanup.
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
            descriptor = os.open(cancel, flags, 0o600)
            os.close(descriptor)
            record['cancel_marker_written'] = True
            record['cancel_marker_fallback'] = True
        except FileExistsError:
            try:
                info = cancel.lstat()
                reparse = getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
                record['cancel_marker_written'] = stat.S_ISREG(info.st_mode) and not reparse
            except BaseException as inspect_error:
                record['cancel_marker_written'] = False
                record['cancel_marker_error'] = f'{type(inspect_error).__name__}: {inspect_error}'
        except BaseException as fallback_error:
            record['cancel_marker_written'] = False
            record['cancel_marker_error'] = f'{type(fallback_error).__name__}: {fallback_error}'


def supervise(command, environment, root, *, timeout=2400, cleanup_timeout=300, pending_interval=30):
    """Bound qualification, then keep supervising its original cleanup to exit."""
    cancel = root/'cancel.json'
    environment = {**environment, 'OPTPILOT_SHARED_NATIVE_CANCEL':str(cancel),
                   'OPTPILOT_SHARED_NATIVE_ROOT':str(root/'workspace')}
    record = {'status':'starting','argv':command,'workspace':str(root/'workspace'),
              'cancel_path':str(cancel),'automatic_kill':False,
              'stdout':str(root/'qualifier.stdout.log'),'stderr':str(root/'qualifier.stderr.log')}
    write_json(root/'supervisor.json', record)
    process = None
    try:
        with (root/'qualifier.stdout.log').open('xb') as stdout, (root/'qualifier.stderr.log').open('xb') as stderr:
            process = subprocess.Popen(command, env=environment, stdout=stdout, stderr=stderr,
                                       stdin=subprocess.DEVNULL, start_new_session=True)
        record.update(status='running',pid=process.pid)
        write_json(root/'supervisor.json', record)
        code = process.wait(timeout=timeout)
    except BaseException as error:
        if process is None:
            record.update(status='launch_failed',child_active=False,error=f'{type(error).__name__}: {error}')
            record_supervision_failure(root,record)
            raise
        record.update(status='cleanup_requested',pid=process.pid,cancel_reason=type(error).__name__,
                      error=f'{type(error).__name__}: {error}')
        request_cleanup(cancel,process,record)
        record_supervision_failure(root,record)
        try:
            code = process.wait(timeout=cleanup_timeout)
        except BaseException as cleanup_error:
            record['cleanup_wait_error'] = f'{type(cleanup_error).__name__}: {cleanup_error}'
            record.update(cleanup_wait_budget_exhausted=isinstance(cleanup_error,subprocess.TimeoutExpired),
                          first_cleanup_wait_failure_at=time.time(),cleanup_observations=0)
            while True:
                try:
                    code = process.poll()
                    record['child_active'] = code is None
                except BaseException as poll_error:
                    code = None
                    record.update(child_active=None,child_poll_error=f'{type(poll_error).__name__}: {poll_error}')
                if code is not None:
                    break
                record.update(status='cleanup_pending',returncode=None,last_observed_at=time.time())
                record['cleanup_observations'] += 1
                if record.get('cancel_marker_written') is not True:
                    request_cleanup(cancel,process,record)
                record_supervision_failure(root,record)
                try:
                    code = process.wait(timeout=pending_interval)
                    break
                except BaseException as pending_error:
                    record['last_cleanup_wait_error'] = f'{type(pending_error).__name__}: {pending_error}'
                    if not isinstance(pending_error,subprocess.TimeoutExpired):
                        try:
                            time.sleep(pending_interval)
                        except BaseException as backoff_error:
                            record['last_cleanup_backoff_error'] = f'{type(backoff_error).__name__}: {backoff_error}'
            record['cleanup_completed_after_initial_wait'] = True
        record.update(status='failed',child_active=False,returncode=code)
        record_supervision_failure(root,record)
        raise RuntimeError(f'Qualification was interrupted and its child exited {code}; evidence {root}.') from error
    record.update(status='failed' if code else 'passed',child_active=False,returncode=code)
    try:
        write_json(root/'supervisor.json', record)
    except BaseException as error:
        record.update(status='failed',error=f'{type(error).__name__}: {error}')
        record_supervision_failure(root,record)
        raise
    if code:
        raise subprocess.CalledProcessError(code, command)
    return record


def native_terminal(native):
    state = native['State']
    return (state['Status'] in {'exited','dead'} and state['Pid'] == 0
            and all(state[key] is False for key in ('Running','Paused','Restarting'))
            and isinstance(state['FinishedAt'],str) and bool(state['FinishedAt'])
            and not state['FinishedAt'].startswith('0001')
            and (state['Status'] != 'dead' or state['Dead'] is True))


def may_remove_workspace(native_cleanup_complete, qualification_passed, errors, keep, cancel_path):
    return (native_cleanup_complete and qualification_passed and not errors and not keep
            and (cancel_path is None or not cancel_path.exists()))


def confirmed_guardian(job, core_state, observed, *, require_success):
    saved = job['status']
    guardian = saved['native']['guardian']
    require(saved == core_state, 'Core and Candidate journal terminal evidence differ.')
    require(saved['status'] in ({'succeeded'} if require_success else TERMINAL)
            and saved['uncertainty'] is False and observed == guardian
            and guardian['status'] == saved['status'] and guardian['uncertainty'] is False
            and guardian['sandbox_empty'] is True and guardian['ended_at'] is not None
            and job['result']['status'] == 'available' and job['result']['value'] == guardian['result'],
            'Guardian lacks matching terminal wait, result, and empty-sandbox evidence.')
    if require_success:
        require(guardian['result']['exit_code'] == 0 and guardian['result']['protocol_error'] is None
                and guardian['result']['cancelled'] is False and guardian['cancel_requested'] is False,
                'Candidate child did not succeed before guardian shutdown.')
    return deepcopy(guardian)


def command_record(arguments, result):
    return {'args':arguments,'returncode':result.returncode,
            'stdout':result.stdout.decode(errors='replace'),'stderr':result.stderr.decode(errors='replace')}


def canonical_image_authority(value):
    """Remove only empty legacy API aliases, preserving every image field."""
    image = deepcopy(value)
    if 'VirtualSize' in image:
        require(type(image.get('Size')) is int and image['Size'] >= 0,
                'Legacy Docker VirtualSize requires a nonnegative integer Size.')
    defaults = {'Container': '', 'ContainerConfig': None, 'VirtualSize': image.get('Size')}
    for key, expected in defaults.items():
        if key in image:
            actual = image.pop(key)
            require(type(actual) is type(expected) and actual == expected,
                    'Non-default legacy Docker image field: ' + key)
    return image


def same_docker_authority(expected, current):
    """Keep full authority equality except three validated image API aliases."""
    if set(expected) != set(current):
        return False
    return all(canonical_image_authority(expected[key]) == canonical_image_authority(current[key])
               if key == 'image' else expected[key] == current[key] for key in expected)


class DockerAuthority:
    """Pin the original provider endpoint, daemon/API/image and socket inode."""
    def __init__(self, backend):
        self.backend = backend
        self.expected = self.snapshot()

    def snapshot(self):
        backend = self.backend
        backend._connect()
        binding = backend.journal.endpoint_identity()
        reader = backend._engine_reader
        require(binding is not None and reader is not None, 'Native provider authority is unavailable.')
        identity = asdict(reader.identity())
        require(binding['daemon_id'] == identity['daemon_id'] and binding['endpoint'].startswith('unix:///'),
                'Provider endpoint/daemon identity differs.')
        socket = Path(binding['endpoint'].removeprefix('unix://')).resolve(strict=True)
        info = socket.stat()
        require(stat.S_ISSOCK(info.st_mode) and identity['endpoint'] == 'unix://'+str(socket), 'Resolved Docker socket differs.')
        image = reader.inspect_image(backend.config['image_id'])
        require(image['Id'] == backend.config['image_id'], 'Immutable Docker image differs.')
        return {'binding':binding,'engine':identity,'socket':[info.st_dev,info.st_ino],
                'image_id':image['Id'],'image':image}

    def check(self):
        require(same_docker_authority(self.expected, self.snapshot()),
                'Original Docker authority, image or socket changed.')

    def command(self, arguments):
        self.check()
        # The provider command additionally verifies its original CLI authority.
        result = self.backend._command(arguments)
        self.check()
        return result

    def inventory(self, label=None):
        args = ['container','ls','--all','--no-trunc','--format','{{.ID}}']
        if label is not None:
            args += ['--filter','label='+label]
        result = self.command(args)
        ids = result.stdout.decode().splitlines()
        require(result.returncode == 0 and not result.stderr.strip() and len(ids) == len(set(ids))
                and all(FULL_ID.fullmatch(value) for value in ids), 'Exact Docker inventory unavailable.')
        return set(ids)


def absent(authority, identity):
    arguments = ['container','inspect','--format','{{.Id}}',identity]
    result = authority.command(arguments)
    error = result.stderr.decode(errors='replace').strip()
    require(result.returncode != 0 and not result.stdout.strip()
            and re.fullmatch(r'(?:Error response from daemon: |Error: )No such (?:container|object): '+identity,error),
            'Docker did not confirm absence of the original full ID.')
    return command_record(arguments,result)


def clean_submission(backend, kind, submission, authority, item, persist, core_state, *, require_success, prior=None):
    """Hold one original submission lock across inspect, stop, rm and absence."""
    with backend.journal.lock(submission):
        item['submission_lock_held'] = True
        job = backend.journal.read(submission)
        require(job is not None and FULL_ID.fullmatch(job['container_id'] or ''), 'Original container full ID is unconfirmed.')
        identity = job['container_id']
        item['container_id'] = identity
        saved = job['status']
        require(saved == core_state() and saved['backend_execution_id'] == identity
                and saved['status'] in ({'succeeded'} if require_success else TERMINAL)
                and saved['uncertainty'] is False,
                'Core and provider lack matching confirmed terminal execution evidence.')
        item['terminal_execution_proof'] = deepcopy(saved)
        persist()
        authority.check()
        if prior is not None:
            require(prior['container_id'] == identity and prior['confirmed_absent'] is True, 'Prior removal scope differs.')
            item.update(prior_exact_removal_confirmed=True,absence=absent(authority,identity),confirmed_absent=True)
            persist()
            return

        def inspect():
            authority.check()
            native = backend._inspect_container(deepcopy(job)) if kind == 'candidate' else backend._inspect(identity,job['request'])
            require(native['Id'] == identity,'Native identity changed.')
            authority.check()
            return native

        native = inspect()
        item.update(ownership_verified=True,native_before=deepcopy(native))
        persist()
        if kind == 'candidate':
            confirmed_guardian(job,core_state(),job['status']['native']['guardian'],require_success=require_success)
        if kind == 'candidate' and native['State']['Status'] == 'running':
            # The evidence guardian remains running after its child succeeds.
            # Save Core/journal plus a fresh RPC proof before stopping it.
            authority.check()
            observed = backend._rpc(job,'inspect')
            authority.check()
            guardian = confirmed_guardian(job,core_state(),observed,require_success=require_success)
            item['guardian_terminal_proof'] = {'core_state':deepcopy(core_state()),'job_status':deepcopy(job['status']),
                'job_result':deepcopy(job['result']),'live_rpc':deepcopy(observed),'submission_lock_held':True}
            persist()
            again = inspect()
            require(again['State']['Status'] == 'running' and again['State']['StartedAt'] == native['State']['StartedAt']
                    and again['State']['Pid'] == native['State']['Pid'] and not again['State']['Paused']
                    and not again['State']['Restarting'], 'Guardian restarted or changed before stop.')
            args = ['container','stop','--timeout','2',identity]
            item['guardian_stop_intent'] = args
            persist()
            result = authority.command(args)
            item['guardian_stop'] = command_record(args,result)
            persist()
            require(result.returncode == 0 and result.stdout.decode().strip() == identity and not result.stderr.strip(),
                    'Guardian stop did not confirm the exact ID.')
            native = inspect()
            item.update(guardian_native_exit_code=native['State']['ExitCode'],candidate_child_result=deepcopy(guardian['result']),
                        candidate_child_result_unchanged=backend.journal.read(submission) == job and core_state() == job['status'])
            require(item['candidate_child_result_unchanged'],'Original Candidate result changed during guardian shutdown.')
        require(native_terminal(native),'Container is not confirmed terminal; retained without removal.')
        item['native_terminal'] = deepcopy(native)
        persist()
        args = ['container','rm',identity]
        item['removal_intent'] = args
        persist()
        result = authority.command(args)
        item['removal'] = command_record(args,result)
        persist()
        require(result.returncode == 0 and result.stdout.decode().strip() == identity and not result.stderr.strip(),
                'Removal did not confirm the exact terminal ID.')
        item.update(absence=absent(authority,identity),confirmed_absent=True)
        persist()


def verify_final_inventory(authority, identities, marker):
    require(not (authority.inventory() & set(identities)), 'Owned full IDs remain in final inventory.')
    require(not authority.inventory(marker), 'Provider-labeled containers remain in final inventory.')
    authority.check()
    return {'exact_ids_absent':sorted(identities),'label':marker,'label_inventory':[],
            'authority':deepcopy(authority.expected)}
