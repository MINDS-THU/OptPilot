"""Observe only this local Generator qualification's four provider journals; request cooperative cleanup."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import threading
import time

GIB = 1024 ** 3
START_FREE_BYTES = 8 * GIB
RUN_FREE_BYTES = 5 * GIB
MAX_SUBMISSIONS = 200
INTERVAL_SECONDS = 2


def disk_gate(root, minimum=START_FREE_BYTES):
    free = shutil.disk_usage(root).free
    if free < minimum:
        raise RuntimeError(f'Disk reserve insufficient: {free} bytes; require {minimum}.')
    return free


class BudgetMonitor:
    def __init__(self, root, image, docker, *, interval=INTERVAL_SECONDS):
        self.root = Path(root)
        self.workspace = self.root / 'workspace'
        self.image = image
        self.docker = str(docker)
        self.interval = interval
        self.pinned = {}
        self.counts = {}
        self.pending = {}
        self.stop_event = threading.Event()
        self.thread = None
        self.record = {'status': 'prepared', 'sample_count': 0, 'cancel_requested': False,
                       'limits': {'max_submissions': MAX_SUBMISSIONS,
                                  'start_free_bytes': START_FREE_BYTES,
                                  'running_free_bytes': RUN_FREE_BYTES,
                                  'sampling_interval_seconds': interval},
                       'scope': 'exact success/cancel Generator and Function provider jobs',
                       'hard_container_ceiling': False, 'docker_contacted_by_monitor': False}

    def save(self):
        temporary = self.root / 'budget-monitor.json.tmp'
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(self.record, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.root / 'budget-monitor.json')

    def cancel(self, reason):
        self.record.update(status='cleanup_requested', cancel_requested=True,
                           cancel_reason=reason, cancel_requested_at=time.time())
        # Existence is the original fixture's cancellation contract. Exclusive
        # creation does not overwrite a supervisor or operator cancellation.
        path = self.root / 'cancel.json'
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise RuntimeError('Existing cancellation path is not an ordinary file.')
            self.record['cancel_marker_existing'] = True
        else:
            with os.fdopen(descriptor, 'w') as stream:
                json.dump({'source': 'local-generator-budget-monitor', 'reason': reason, 'at': time.time()}, stream)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
        self.record['cancel_marker_written'] = True

    def read_provider(self, name, kind):
        key = name + '/' + kind
        directory = self.workspace / name / ('generator' if kind == 'generator' else 'local/providers/functions')
        path = directory / 'execution.sqlite3'
        for entry in (self.workspace, self.workspace / name, self.workspace / name / 'local', self.workspace / name / 'local/providers', directory, path,
                      path.with_name(path.name + '-wal'), path.with_name(path.name + '-shm')):
            if entry.is_symlink():
                raise ValueError('Unexpected symlink in original provider scope: ' + str(entry))
        if not path.exists():
            if key in self.pinned or key in self.pending:
                raise ValueError('Original provider journal disappeared: ' + key)
            return {'status': 'not_created', 'submissions': 0}
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Provider journal is not an ordinary file: ' + key)
        inode = [info.st_dev, info.st_ino]
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                db.execute('PRAGMA query_only=ON')
                db.execute('BEGIN')
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                if not {'provider', 'jobs'} <= tables:
                    raise sqlite3.OperationalError('Provider journal not initialized')
                rows = db.execute('SELECT identity,config,endpoint FROM provider').fetchall()
                if len(rows) != 1:
                    raise sqlite3.OperationalError('Provider identity not initialized')
                identity, configuration, endpoint = rows[0]
                count, = db.execute('SELECT COUNT(*) FROM jobs').fetchone()
        except sqlite3.OperationalError:
            first = self.pending.setdefault(key, time.monotonic())
            if key in self.pinned or time.monotonic() - first >= 10:
                raise
            return {'status': 'initializing', 'submissions': 0, 'inode': inode}
        fixed = json.loads(configuration)
        config = fixed['config']
        if (not isinstance(identity, str) or not identity.startswith('docker-backend-')
                or config['state_dir'] != str(directory)
                or config['resource_store'] != str(self.workspace / name / 'store')
                or config['image_id'] != self.image or config['docker_command'] != self.docker
                or config.get('native_engine_reads') is not True
                or config['timeout_seconds'] != (600 if kind == 'generator' else 30)):
            raise ValueError('Provider configuration differs from exact new test scope: ' + key)
        current = {'inode': inode, 'identity': identity, 'configuration': configuration}
        if key not in self.pinned:
            if any(value['identity'] == identity for value in self.pinned.values()):
                raise ValueError('Provider identity unexpectedly shared: ' + key)
            self.pinned[key] = current
        if self.pinned[key] != current:
            raise ValueError('Original provider authority changed: ' + key)
        if count < self.counts.get(key, 0):
            raise ValueError('Original provider submission history decreased: ' + key)
        self.counts[key] = count
        self.pending.pop(key, None)
        return {'status': 'observed', 'path': str(path), 'inode': inode,
                'provider_id': identity, 'submissions': count,
                'endpoint_recorded': endpoint is not None}

    def sample(self):
        free = shutil.disk_usage(self.root).free
        providers = {name + '/' + kind: self.read_provider(name, kind)
                     for name in ('success', 'cancel') for kind in ('generator', 'functions')}
        total = sum(value['submissions'] for value in providers.values())
        self.record.update(status='observing', sample_count=self.record['sample_count'] + 1,
                           observed_at=time.time(), free_bytes=free, submissions=total,
                           providers=providers, pinned_providers=self.pinned)
        if free < RUN_FREE_BYTES:
            self.cancel('disk_reserve_below_5_GiB')
        elif sum(value['submissions'] for key,value in providers.items() if key.endswith('/generator')) > 3:
            self.cancel('generator_submissions_exceeded_3')
        elif total > MAX_SUBMISSIONS:
            self.cancel('provider_submissions_exceeded_200')
        self.save()

    def loop(self):
        try:
            while not self.stop_event.wait(self.interval):
                self.sample()
                if self.record['cancel_requested']:
                    return
        except BaseException as error:
            self.record['error'] = f'{type(error).__name__}: {error}'
            try:
                self.cancel('budget_monitor_observation_failed')
            finally:
                self.save()

    def start(self):
        self.record['start_free_bytes'] = disk_gate(self.root)
        self.sample()
        if self.record['cancel_requested']:
            raise RuntimeError('Budget monitor refused to start qualification.')
        self.thread = threading.Thread(target=self.loop, name='local-generator-budget-monitor', daemon=True)
        self.thread.start()

    def finish(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=10)
            if self.thread.is_alive():
                raise RuntimeError('Budget monitor did not finish observing original journals.')
        if not self.record['cancel_requested']:
            self.sample()
            if not self.record['cancel_requested']:
                self.record['status'] = 'stopped'
        self.record['finished_at'] = time.time()
        self.save()

