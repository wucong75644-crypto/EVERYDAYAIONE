"""Nonblocking host slots for opt-in background pools on the same service UID.

A slot covers one active operation, never its queued candidate. Local file locks
are released by the OS on process death. Durable ownership lives in PostgreSQL.
"""
import fcntl
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

import psutil
from loguru import logger


def available_fraction():
    memory = psutil.virtual_memory()
    free, total = memory.available, memory.total
    # Take the more restrictive of host and local cgroup v2 headroom.
    try:
        group = next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines()
                     if line.startswith('0::'))
        base = Path('/sys/fs/cgroup') / group.lstrip('/')
        maximum = (base / 'memory.max').read_text().strip()
        if maximum.isdecimal() and int(maximum):
            current = int((base / 'memory.current').read_text())
            return min(free / total, max(0, int(maximum) - current) / int(maximum))
    except (OSError, StopIteration, ValueError):
        pass
    return free / total


class HostAdmission:
    def __init__(self, pool, capacity):
        if not pool or not pool.replace('-', '').isalnum():
            raise ValueError('invalid background pool')
        self.pool = pool
        self.capacity = capacity
        self.directory = Path(tempfile.gettempdir()) / f'everydayai-jobs-{os.geteuid()}'
        self.limit = capacity
        self.recover_after = 0.0

    def refresh(self):
        # Linux is the deployment platform. Other systems retain the host cap.
        if sys.platform != 'linux':
            return
        try:
            ratio = available_fraction()
        except (OSError, ValueError, psutil.Error):
            ratio = 0
        target = (0 if ratio < .20 else
                  max(1, self.capacity // 2) if ratio < .30 else self.capacity)
        now = time.monotonic()
        if target < self.limit:
            self.recover_after = now + 15
        elif target > self.limit and now < self.recover_after:
            return
        if target != self.limit:
            logger.warning('background_capacity | pool={} available={:.3f} limit={}',
                           self.pool, ratio, target)
            self.limit = target

    def acquire(self):
        if not self.limit:
            return None
        try:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            info = self.directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PermissionError('unsafe slot directory')
            for slot in range(self.limit):
                fd = os.open(self.directory / f'{self.pool}-{slot}',
                             os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except BlockingIOError:
                    os.close(fd)
                except BaseException:
                    os.close(fd)
                    raise
        except OSError as error:
            logger.warning('background_slot_unavailable | pool={} errno={}', self.pool, error.errno)
        return None
