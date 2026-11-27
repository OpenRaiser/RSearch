"""Local incident delivery, not a job scheduler. Wake != claim != verified output.

The native Stop/SessionStart hook waits asynchronously. Its exit 2 wakes only the owning
session. A role can claim a *current* incident with a bounded recheck time. No method here
contacts a service, starts a session, changes the gate, or resubmits work.
"""
import json
import os
import sys
import time
from pathlib import Path

from rsearch_health import REPAIR_SECONDS, alert_text, health, observed_state, poll_seconds, snapshot_path, watcher_lease, watcher_live
from rsearch_io import read_json, write_text
from rsearch_lib import control_dir, gate, run_home, run_id
from rsearch_work import notice as work_notice

ROLES = ('worker', 'advisor')
MAX_RECHECK_MINUTES = 240


def role_for(root):
    role = os.environ.get('RSEARCH_ROLE')
    if (role not in ROLES or os.path.realpath(os.environ.get('RSEARCH_DIR') or os.curdir) != os.path.realpath(root)
            or os.environ.get('RSEARCH_RUN', run_id(root)) != run_id(root)):
        raise ValueError('listen/ack must run in this project’s worker or advisor session')
    return role


def rt(root):
    return Path(control_dir(root)) / 'runtime'


def receivers(a, at):
    """Before the deadline only the assignee is paged. Afterwards the owner stays included so
    an advisor review never permanently hijacks a worker incident into an advisor-only loop."""
    record = a['handoff']
    if record['state'] == 'CLAIMED':
        return ()
    if record['state'] == 'RECHECK_DUE':
        return {a['owner'], record['by'], 'advisor'}
    return {a['owner'], 'advisor'} if at >= record['due_at'] else {a['owner']}


def attach_claims(root, report, at=None):
    at = time.time() if at is None else at
    claims = read_json(rt(root) / 'handoffs.json', {})
    for a in report['alerts']:
        record = claims.get(a['kr'], {})
        if record.get('id') == a['id']:
            a['handoff'] = dict(record, state='CLAIMED' if at < record['due_at'] else 'RECHECK_DUE')
        else:
            a['handoff'] = {'state': 'UNCLAIMED', 'due_at': a['opened_at'] + REPAIR_SECONDS}
    return report


def stage_frontier(state, version):
    """Stage/attempt boundaries, not rows, timestamps or poll counts."""
    return [state.get('cycle'), version, sorted(
        [key, lane.get('scope'), lane.get('stage'), lane.get('execution'), lane.get('attempt'), lane['met']]
        for key, lane in state.get('lanes', {}).items())]


def run_state(root):
    """-> (state, locked version) of a locked, unpaused run; (None, version) otherwise."""
    gate_dir, version = gate(root)
    if not gate_dir or (rt(root) / 'PAUSED').exists():
        return None, version
    return read_json(Path(run_home(root)) / 'state.json', {}), version


def review_entry(root):
    """Identity of the current entry into REVIEW, or None. Each entry wakes the advisor once."""
    state, _ = run_state(root)
    if not state or state.get('last_status') != 'REVIEW':
        return None
    return [state.get('cycle'), state.get('status_since')]


def pending(root):
    """Only signal changes from the current locked cycle can wake a role."""
    state, version = run_state(root)
    if not state or state.get('last_status') in ('DONE', 'REVIEW'):
        return None, None
    snap = read_json(snapshot_path(root), {})
    if snap.get('version') != version or snap.get('cycle') != state.get('cycle'):
        return [], None
    observed = observed_state(root, state, snap)
    alerts = attach_claims(root, health(observed))['alerts']
    before = state.get('wait_frontier')
    if before and before[:2] == [state.get('cycle'), version] and state.get('last_status') == 'WORKING':
        after = stage_frontier(observed, version)
        if after != before:
            return alerts, after
    return alerts, None


def current(root):
    return pending(root)[0]


def acknowledge(root, token, note, minutes, *, handback=False):
    """Caller just ran a fresh patrol and holds its lock. A stale token can never claim another attempt."""
    role = role_for(root)
    now = time.time()
    note = ' '.join(note.split())
    if not note or len(note) > 500 or not 1 <= minutes <= MAX_RECHECK_MINUTES:
        raise ValueError(f'give an action or blocker (1–500 characters) and a recheck in 1–{MAX_RECHECK_MINUTES} minutes')
    a = next((a for a in current(root) or () if a['id'] == token), None)
    if not a:
        raise ValueError('this incident is no longer current; re-read the latest receipts; do not resubmit')
    previous = a['handoff']
    if previous.get('by') != role and role not in receivers(a, now):
        raise ValueError('this incident belongs to another responder; do not duplicate their action')
    assignee = a['owner'] if (handback and role == 'advisor') else role
    if (previous['state'] == 'CLAIMED' and previous.get('by') == assignee
            and previous.get('note') == note and previous.get('minutes') == minutes):
        return previous  # retry of the same ack must not extend its deadline
    record = dict(id=token, by=assignee, at=now, due_at=now + 60 * minutes, minutes=minutes,
                  note=note, attempt=a['attempt'], evidence=a['evidence'])
    if assignee != role:
        record['reviewed_by'] = role
    path = rt(root) / 'handoffs.json'
    claims = read_json(path, {})
    claims[a['kr']] = record
    write_text(str(path), json.dumps(claims, ensure_ascii=False), sync=True)
    return dict(record, state='CLAIMED')


def wait_for_wake(root, *, native=False):
    """One outstanding waiter per role. Stop/SessionStart re-arm this with asyncRewake.
    Already seen and still unclaimed is not a new notification every poll; a missed
    pickup or a missed recheck gets another notification at its own deadline.
    """
    role = role_for(root)
    directory = rt(root); directory.mkdir(parents=True, exist_ok=True)
    marker = directory / ('wake-seen-' + role + '.json')
    with watcher_lease(directory, create=True, name='wake-' + role + '.lock') as lease:
        if lease is None:
            return 0  # already armed by this role; not an incident
        held = os.dup(lease.fileno())  # keep the lease, not the short status/start interlock
    with os.fdopen(held) as _lease:
        seen = read_json(marker, {})

        def deliver(notices):
            write_text(str(marker), json.dumps(seen), sync=True)
            print('rsearch: ' + '\n'.join(notices), file=sys.stderr if native else sys.stdout, flush=True)
            return 2 if native else 0

        while True:
            alerts, frontier = pending(root)
            if alerts is None:
                review = review_entry(root) if role == 'advisor' else None
                if review is None:
                    return 0
                if seen.get('review') != review:
                    seen['review'] = review
                    return deliver(['Entered REVIEW: all KRs are met, awaiting independent acceptance. '
                                    'Verify locked checks and real deliverables; run `okr-check accept DIR` if valid, '
                                    'or give the worker exact verification criteria for any gap.'])
                time.sleep(min(10., poll_seconds()))
                continue
            now = time.time(); notices = []
            for a in alerts:
                h = a['handoff']
                if role not in receivers(a, now):
                    continue
                key = [a['id'], h['state'], h['due_at'], now >= h['due_at']]
                if seen.get(a['kr']) == key:
                    continue
                seen[a['kr']] = key
                notices.append(alert_text([a]))
            if notices:
                notices.insert(0, 'Verify the latest receipt and claim with `okr-check ack DIR ID --note "action or blocker" --recheck-min 15`.')
            if role == 'worker' and frontier is not None and seen.get('frontier') != frontier:
                seen['frontier'] = frontier
                notices.append('Stage transition detected while waiting: check artifacts, in-flight requests, and resource occupancy; '
                               'hand off ready artifacts and free resources for the next item without waiting for full-batch scoring.')
            if role == 'worker':
                batch, text = work_notice(root)
                if text and seen.get('work') != batch:
                    seen['work'] = batch
                    notices.append(text)
            if notices:
                return deliver(notices)
            time.sleep(min(10., poll_seconds()))


def armed(root, role):
    """A live OS lease, not a stale heartbeat. --status does not create or modify files."""
    return watcher_live(rt(root), name='wake-' + role + '.lock')
