"""Provenance for the files passed to a native session. Disk contents aren't a live settings receipt."""
import hashlib
import os
import stat

from rsearch_io import write_text

VERSION = 1
LIMIT = 1 << 20


def regular_path(path):
    """Reject linked parents, linked files and non-regular files, including dangling links."""
    if os.path.realpath(path) != path:
        raise OSError(f"{path} contains a symbolic link")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise OSError(f"{path} is not a single regular file")
    return st


def disk_hash(path):
    st = regular_path(path)
    if st is None:
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as f:
        actual = os.fstat(f.fileno())
        if not os.path.samestat(actual, st) or actual.st_nlink != 1 or actual.st_size > LIMIT:
            raise OSError(f"{path} changed or exceeds 1 MiB")
        data = f.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise OSError(f"{path} exceeds 1 MiB")
    return hashlib.sha256(data).hexdigest()


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def live_settings(receipt, process, settings_hash):
    if process is None:
        return 'not_observed'
    if receipt.get('staged_for') == process:
        return 'reload_required'
    launch = receipt.get('launch', {})
    if launch.get('process') != process:
        return 'unknown'
    return 'launch_matched' if launch.get('sha256') == settings_hash else 'reload_required'


def inspect(files, record, process):
    """files maps names to (path, desired text, optional exact public pre-sampler rendering)."""
    receipt = record.get('generated_policy', {})
    valid = (isinstance(receipt, dict) and (not receipt or receipt.get('version') == VERSION)
             and isinstance(receipt.get('files', {}), dict) and isinstance(receipt.get('launch', {}), dict))
    contents, messages = {}, []
    for name, (path, text, previous) in files.items():
        expected, actual = digest(text), None
        try:
            if not valid:
                raise ValueError('unsupported generated_policy receipt in sessions.json')
            actual = disk_hash(path)
            owned = receipt.get('files', {})
            if actual is None:
                state = 'missing'
            elif actual == expected:
                state = 'current'
            elif actual == owned.get(name) or (not receipt and previous and actual == digest(previous)):
                state = 'drift'
            else:
                raise ValueError('unrecognized or locally edited contents')
        except (OSError, ValueError) as exc:
            state = 'conflict'
            messages.append(f'{path}: {exc}; left untouched. Inspect and move custom files aside before retrying.')
        contents[name] = dict(path=path, state=state, disk_sha256=actual, expected_sha256=expected)

    live = live_settings(receipt if valid else {}, process, contents['settings']['expected_sha256'])
    return dict(version=VERSION, files=contents, live_settings=live, messages=messages)


def stage(files, record, process, guard):
    plan = inspect(files, record, process)
    if plan['messages']:
        raise ValueError('; '.join(plan['messages']))
    changed = []
    for name, item in plan['files'].items():
        if item['state'] != 'current':
            path, text, _ = files[name]
            guard()
            if disk_hash(path) != item['disk_sha256']:
                raise ValueError(f'{path} changed since inspection; left untouched')
            write_text(path, text)
            changed.append(name)
    receipt = record.setdefault('generated_policy', {})
    receipt.update(version=VERSION, files={k: f['expected_sha256'] for k, f in plan['files'].items()})
    if process is not None and 'settings' in changed:
        receipt['staged_for'] = process
    return changed
