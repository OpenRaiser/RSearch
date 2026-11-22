"""Deliver incidents to a session. Acknowledging an incident never starts or retries a job."""
import fcntl
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from rsearch_health import REPAIR_SECONDS, alert_text, health, observed_state, poll_seconds, read_snapshot, watcher_lease, watcher_live
from rsearch_io import load_object, write_text
from rsearch_lib import control_dir, gate, load_state, run_id

ROLES = ('worker', 'advisor')


def runtime(root):
    return Path(control_dir(root)) / 'runtime'


def role_for(root):
    role = os.getenv('RSEARCH_ROLE')
    if (role not in ROLES or os.path.realpath(os.getenv('RSEARCH_DIR') or '.') != os.path.realpath(root)
            or os.getenv('RSEARCH_RUN', run_id(root)) != run_id(root)):
        raise ValueError('run this command in the worker or advisor session for this project')
    return role


def load(path):
    try:
        return load_object(path)
    except FileNotFoundError:
        return {}


def attach_claims(root, report, at=None):
    at = time.time() if at is None else at
    try:
        claims = load(runtime(root) / 'handoffs.json') if report['alerts'] else {}
    except (OSError, ValueError):
        # An unreadable receipt must not turn a claimed incident into an unclaimed one.
        for a in report['alerts']:
            a['handoff'] = dict(state='UNKNOWN', due_at=a['opened_at'], note='Cannot read handoffs.json')
        return report
    for a in report['alerts']:
        h = claims.get(a['kr'], {})
        if h.get('id') == a['id']:
            a['handoff'] = dict(h, state='CLAIMED' if at < h['due_at'] else 'RECHECK_DUE')
        else:
            a['handoff'] = dict(state='UNCLAIMED', due_at=a['opened_at'] + REPAIR_SECONDS)
    return report


def current(root):
    directory, version = gate(root)
    st = load_state(root)
    if not directory or (runtime(root) / 'PAUSED').exists() or st.get('last_status') in ('DONE', 'REVIEW'):
        return None
    snap = read_snapshot(root)
    if snap.get('version') != version or snap.get('cycle') != st.get('cycle'):
        return []
    return attach_claims(root, health(observed_state(root, st, snapshot=snap)))['alerts']


def receivers(alert, at):
    h = alert['handoff']
    if h['state'] == 'UNKNOWN':
        return {'advisor'}  # inspect the handoff record; this does not authorize reassignment
    if h['state'] == 'CLAIMED':
        return set()
    roles = {h.get('by', alert['owner'])}
    if at >= h['due_at']:
        roles.add('advisor')
    return roles


def claim(root, token, note, minutes, alerts, event):
    role, now = role_for(root), time.time()
    note = ' '.join(note.split())
    if not note or len(note) > 500 or not 1 <= minutes <= 60:
        raise ValueError('give an action or blocker (1–500 characters) and a recheck time in 1–60 minutes')
    a = next((a for a in alerts if a['id'] == token), None)
    if not a:
        raise ValueError('incident is no longer current; check the latest receipt before acting')
    previous = a['handoff']
    if previous['state'] == 'UNKNOWN':
        raise ValueError('handoffs.json is unreadable; inspect it before reassigning work')
    if previous.get('by') != role and role not in receivers(a, now):
        raise ValueError('another responder owns this incident')
    if previous['state'] == 'CLAIMED' and previous['note'] == note and previous['minutes'] == minutes:
        return previous
    record = dict(id=token, by=role, note=note, at=now, minutes=minutes, due_at=now + 60 * minutes,
                  attempt=a['attempt'], evidence=a['evidence'])
    path = runtime(root) / 'handoffs.json'
    claims = load(path)
    claims[a['kr']] = record
    write_text(path, json.dumps(claims), sync=True)
    event(root, 'ack', f"{token}: {note} (recheck at {record['due_at']:.0f})")
    return dict(record, state='CLAIMED')


def armed(root, role):
    return watcher_live(runtime(root), name=f'wake-{role}.lock')


def wait_for_wake(root, *, native=False):
    role = role_for(root)
    directory = runtime(root)
    with watcher_lease(directory, create=True, name=f'wake-{role}.lock') as lease:
        if lease is None:
            return 0
        fd = os.dup(lease.fileno())  # keep the lease, not the short start/liveness lock
    marker = directory / f'wake-seen-{role}.json'
    with os.fdopen(fd):
        seen = load(marker)
        while (alerts := current(root)) is not None:
            now = time.time()
            notices = []
            for a in alerts:
                h = a['handoff']
                key = [a['id'], h['state'], h['due_at'], now >= h['due_at']]
                if role in receivers(a, now) and seen.get(a['kr']) != key:
                    seen[a['kr']] = key
                    notices.append(a)
            if notices:
                write_text(marker, json.dumps(seen), sync=True)
                print(alert_text(notices), file=sys.stderr if native else sys.stdout, flush=True)
                return 2 if native else 0  # asyncRewake uses exit 2 to wake an idle model
            time.sleep(min(10, poll_seconds()))
    return 0


def notify_after_tool(root, session_id):
    role = os.getenv('RSEARCH_ROLE')
    alerts = [a for a in current(root) or [] if role in receivers(a, time.time())]
    if not alerts:
        return
    key = json.dumps([(a['id'], a['reason']) for a in alerts])
    tag = hashlib.sha256(str(session_id or role).encode()).hexdigest()[:20]
    marker = runtime(root) / f'notified-{tag}'
    with marker.open('a+') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        if f.read() == key:
            return
        f.seek(0)
        f.truncate()
        f.write(key)
    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': alert_text(alerts)}}))
