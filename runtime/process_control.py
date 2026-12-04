"""Track and stop owned process groups, including restricted native sandboxes."""
import json
import os
from pathlib import Path
import signal
import subprocess

JOURNAL_ENV = 'J2_PROCESS_JOURNAL'


def record(process, journal):
    if not journal:
        return
    path = Path(journal)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, 'a') as stream:
        # Every recorded child is created with start_new_session=True.
        stream.write(json.dumps({'pid': process.pid, 'ppid': os.getpid(), 'pgid': process.pid}) + '\n')


def owned_groups(process, journal=None):
    if journal:
        path = Path(journal)
        if not path.is_file() or path.stat().st_size > 1_000_000:
            raise RuntimeError('process_journal_missing_or_too_large')
        rows = []
        for line in path.read_text().splitlines():
            row = json.loads(line)
            if (set(row) != {'pid', 'ppid', 'pgid'} or any(type(v) is not int or v <= 0 for v in row.values())
                    or row['pid'] != row['pgid']):
                raise RuntimeError('process_journal_invalid')
            rows.append((row['pid'], row['ppid'], row['pgid']))
    else:
        snapshot = subprocess.check_output(['ps', '-eo', 'pid=,ppid=,pgid='], text=True, timeout=5)
        rows = [tuple(map(int, line.split())) for line in snapshot.splitlines()]
    descendants = {process.pid}
    while True:
        found = {pid for pid, parent, _ in rows if parent in descendants}
        if found.issubset(descendants):
            break
        descendants.update(found)
    groups = {process.pid} | {group for pid, _, group in rows if pid in descendants}
    if os.getpgrp() in groups or 1 in groups:
        raise RuntimeError('stage_process_group_not_isolated')
    return groups


def stop(process, grace, journal=None):
    groups = owned_groups(process, journal)
    def send(signum):
        for group in groups:
            try:
                os.killpg(group, signum)
            except ProcessLookupError:
                pass
    send(signal.SIGTERM)
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    finally:
        send(signal.SIGKILL)
    return process.wait()
