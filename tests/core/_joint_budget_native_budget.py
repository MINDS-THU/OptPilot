"""Small read-only observer for this qualification's two exact providers."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import threading
import time

from _simcraft_shared_native_guard import write_json

START_BYTES = 8 * 1024**3
RUN_BYTES = 5 * 1024**3


def disk_gate(root):
    free = shutil.disk_usage(root).free
    if free < START_BYTES:
        raise RuntimeError(f'Start disk reserve {free} below {START_BYTES}.')
    return free


class Monitor:
    """Observation ceiling requests cancellation, never claimed as a hard cap."""
    def __init__(self, root):
        self.root = Path(root)
        self.stop = threading.Event()
        self.thread = None
        self.pinned = {}
        self.record = {'status': 'prepared', 'samples': 0, 'cancel_requested': False,
            'interval_seconds': 2, 'running_disk_bytes': RUN_BYTES,
            'max_observed_submissions': 10, 'hard_container_ceiling': False,
            'docker_contacted': False, 'counts': {}}

    def cancel(self, reason):
        self.record.update(status='cleanup_requested', cancel_requested=True, reason=reason)
        marker = self.root / 'cancel.json'
        try:
            descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            if not stat.S_ISREG(marker.lstat().st_mode):
                raise RuntimeError('Cancellation marker is not an ordinary file.')
        else:
            with os.fdopen(descriptor, 'w') as stream:
                json.dump({'source': 'joint-budget-monitor', 'reason': reason, 'at': time.time()}, stream)
                stream.flush()
                os.fsync(stream.fileno())

    def sample(self):
        self.record['samples'] += 1
        free = shutil.disk_usage(self.root).free
        self.record['free_bytes'] = free
        if free < RUN_BYTES:
            self.cancel('Running disk reserve below 5 GiB.')
        case = self.root / 'workspace/case'
        for kind, relative in [('simulation', 'simulation'), ('functions', 'local/providers/functions')]:
            path = case / relative / 'execution.sqlite3'
            if not path.exists():
                if kind in self.pinned:
                    raise RuntimeError('Original provider journal disappeared.')
                continue
            if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != self.root.parent):
                raise RuntimeError('Provider journal path must not contain symlinks.')
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                db.execute('PRAGMA query_only=ON')
                db.execute('BEGIN')
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {'provider', 'jobs'} <= tables:
                    continue  # Constructor initialization; no submissions yet.
                identities = list(db.execute('SELECT identity,config FROM provider'))
                if not identities:
                    continue
                if len(identities) != 1:
                    raise RuntimeError('Ambiguous original provider.')
                identity, config = identities[0]
                saved = json.loads(config)['config']
                if Path(saved['state_dir']) != path.parent or Path(saved['resource_store']) != case / 'store':
                    raise RuntimeError('Original provider scope differs.')
                submissions = {row[0] for row in db.execute('SELECT submission FROM jobs')}
                old = self.pinned.get(kind)
                if old and (old['identity'] != identity or old['config'] != config or not old['submissions'] <= submissions):
                    raise RuntimeError('Original provider identity/history changed.')
                self.pinned[kind] = {'identity': identity, 'config': config, 'submissions': submissions}
                self.record['counts'][kind] = len(submissions)
        if sum(self.record['counts'].values()) > 10:
            self.cancel('More than 10 original provider submissions observed.')
        write_json(self.root / 'budget-monitor.json', self.record)

    def loop(self):
        while not self.stop.wait(2):
            try:
                self.sample()
            except BaseException as error:
                self.cancel(f'Observer failure: {type(error).__name__}: {error}')
                write_json(self.root / 'budget-monitor.json', self.record)
                return

    def start(self):
        self.sample()
        self.thread = threading.Thread(target=self.loop, name='joint-budget-observer', daemon=True)
        self.thread.start()

    def finish(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(10)
            if self.thread.is_alive():
                raise RuntimeError('Resource observer did not stop.')
        self.sample()
        if not self.record['cancel_requested']:
            self.record['status'] = 'completed'
        write_json(self.root / 'budget-monitor.json', self.record)
