"""Local snapshots and JSON records shared by the rsearch commands."""
import json
import os
import stat
import time
import uuid


def read_bytes(path, limit=-1):
    def nonblocking(name, flags):
        return os.open(name, flags | os.O_NONBLOCK | os.O_NOCTTY)

    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError("not a regular file: %s" % path)
    with open(path, "rb", opener=nonblocking) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError("not a regular file: %s" % path)
        return f.read(limit)


def read_text(path, limit=4 << 20):
    """A bounded UTF-8 snapshot, or empty text if the file is absent or not regular."""
    try:
        return read_bytes(path, limit).decode("utf-8", "replace")
    except OSError:
        return ""


def _publish(path, text, *, replace, sync):
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(parent, ".rsearch-%s.tmp" % uuid.uuid4().hex)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if replace else 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if sync:
                f.flush()
                os.fsync(f.fileno())
        if replace:
            os.replace(tmp, path)
            tmp = None
        else:
            os.link(tmp, path)  # publish a complete file only if the name is still free
    finally:
        if tmp is not None:
            os.unlink(tmp)


def write_text(path, text, *, sync=False):
    """Atomically replace the directory entry, never a symlink's target."""
    _publish(path, text, replace=True, sync=sync)


def create_json(path, data):
    _publish(path, json.dumps(data, ensure_ascii=False, indent=1), replace=False, sync=False)


def load_object(path, *, limit=4 << 20):
    """Read a JSON object; callers decide whether a missing or invalid record is recoverable."""
    raw = read_bytes(path, limit + 1 if limit >= 0 else -1)
    if limit >= 0 and len(raw) > limit:
        raise ValueError(f'JSON object exceeds {limit} bytes: {path}')
    data = json.loads(raw.decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError(f'expected a JSON object: {path}')
    return data


def read_json(path, settle=False, *, limit=-1):
    for attempt in range(100 if settle else 1):
        try:
            return load_object(path, limit=limit)
        except OSError:
            return None
        except (ValueError, RecursionError):
            pass
        if settle and attempt < 99:
            time.sleep(0.005)
    return None


def iter_records(directory):
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return
    for name in names:
        if name.endswith(".json") and not name.startswith("."):
            record = read_json(os.path.join(directory, name))
            if record:
                yield record
