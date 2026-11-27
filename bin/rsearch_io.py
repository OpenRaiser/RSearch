"""Local text snapshots, locks, timestamps, and hashes shared across rsearch modules."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import stat
import time
import uuid


class RecordError(ValueError):
    pass


def now_str():
    return time.strftime('%Y-%m-%d %H:%M:%S')


def now_tz():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_text(text):
    return sha256_bytes(text.encode('utf-8'))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def local_path(path, *, file=False):
    """Control records must not follow a linked parent/leaf or overwrite a shared inode."""
    if os.path.realpath(path) != os.path.abspath(path):
        raise RecordError(f'linked control path is not permitted: {path}')
    if file and os.path.lexists(path):
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise RecordError(f'expected a single regular control file: {path}')
    return path


@contextmanager
def record_lock(directory, name='.lock', *, blocking=True):
    os.makedirs(local_path(directory), exist_ok=True)
    path = local_path(os.path.join(directory, name), file=True)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), 'r+') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            raise RecordError(f'{name} is busy; retry the same request') from None
        yield


def read_text(path, limit=4 << 20):
    try:
        if os.path.isfile(path):
            with open(path, 'rb') as f:
                return f.read(limit).decode('utf-8', 'replace')
    except OSError:
        pass
    return ''


def read_json(path, default=None):
    text = read_text(path)
    if text:
        try:
            data = json.loads(text)
            if default is None or isinstance(data, type(default)):
                return data
        except ValueError:
            pass
    return default.copy() if isinstance(default, (dict, list)) else default


def write_text(path, text, *, sync=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f'{path}.{uuid.uuid4().hex}.tmp'
    f = open(tmp, 'x', encoding='utf-8')
    try:
        with f:
            f.write(text)
            if sync:
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp, path)
        if sync:
            directory = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
