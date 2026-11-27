"""Durable Main -> primary Worker execution orders and structured idempotent external events.
A wake is a hint, a claim is ownership, not an external submission. No IPC, model, or job calls.
"""
import argparse
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time

from rsearch_io import RecordError, local_path, read_json, record_lock, sha256_bytes, write_text
from rsearch_lib import SKILL, control_dir, gate, run_home, run_id

KEY = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}')
PLATFORM = ('submitted', 'allocated', 'step')
STAGES = ('progress', *PLATFORM, 'blocked', 'done')
ORDER_STATES = ('open', 'claimed', 'done', 'cancelled')
REMIND_SECONDS = 5 * 60


def runtime(root):
    return Path(control_dir(root)) / 'runtime'


def phase(root):
    return read_json(Path(run_home(root)) / 'state.json', {})


def primary_session(root, manifest=None):
    """Fence out sub-workers, a different project, and a superseded primary session."""
    env = os.environ
    if (env.get('RSEARCH_ROLE') != 'worker' or not env.get('RSEARCH_DIR')
            or Path(env['RSEARCH_DIR']).resolve() != Path(root).resolve() or env.get('RSEARCH_RUN') != run_id(root)):
        raise RecordError('only this project’s primary Worker can claim, report or manage specialists')
    if manifest is None:
        manifest = read_json(local_path(runtime(root) / 'sessions.json', file=True), {})
    worker = manifest.get('roles', {}).get('worker', {})
    sid = env.get('CLAUDE_CODE_SESSION_ID')
    if not sid and (pid := env.get('CLAUDE_PID', '')).isdigit():
        home = Path(env.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')
        native = read_json(home / 'sessions' / (pid + '.json'), {})
        if str(native.get('pid')) == pid and os.path.realpath(native.get('cwd') or '/') == os.path.realpath(root):
            sid = native.get('sessionId')
    if not sid or sid != worker.get('session_id') or worker.get('retired') or 'pending_launch' in worker:
        raise RecordError('primary Worker session ID does not match the enrolled session; no action taken')
    return sid


def _require_main(root, action):
    if os.environ.get('RSEARCH_ROLE') or os.environ.get('RSEARCH_RUN'):
        raise RecordError(f'only Main can {action}')
    registered = read_json(local_path(runtime(root) / 'main.json', file=True), {}).get('caller_id')
    if registered and registered != os.environ.get('CLAUDE_CODE_SESSION_ID'):
        raise RecordError('this window is not the registered Main for the project')


def _text(value, name, limit=2000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise RecordError(f'{name} must contain 1–{limit} characters')
    return value.strip()


def _key(value):
    if not KEY.fullmatch(value or ''):
        raise RecordError('use a stable ID/lane of 1–80 letters, digits, dots, underscores or hyphens')
    return value


def _folder(root, state):
    return local_path(runtime(root) / 'work' / str(int(state.get('cycle', 0))))


def _events_path(root, state):
    return local_path(_folder(root, state) / '_events.json', file=True)


def _read_events(root, state):
    path = _events_path(root, state)
    if not path.is_file():
        return []
    data = read_json(path, None)
    if not isinstance(data, list) or not all(isinstance(x, dict) and x.get('key') for x in data):
        raise RecordError(f'invalid external event ledger: {path}; not overwriting it')
    return data


def _read(path):
    try:
        with local_path(path, file=True).open(encoding='utf-8') as f:
            doc = json.load(f)
    except FileNotFoundError:
        return None
    if (not isinstance(doc, dict) or doc.get('id') != path.stem or str(doc.get('cycle')) != path.parent.name
            or doc.get('state') not in ORDER_STATES or not isinstance(doc.get('offered_at'), (int, float))
            or not all(isinstance(doc.get(k), str) and doc[k] for k in ('goal', 'bounds', 'first'))
            or not all(isinstance(doc.get(k), list) and all(isinstance(v, dict) for v in doc[k])
                       for k in ('receipts', 'transfers'))):
        raise RecordError(f'invalid work record: {path}; not overwriting it')
    return doc


def _orders(root, state):
    folder = _folder(root, state)
    if not folder.is_dir():
        return []
    return [r for p in sorted(folder.glob('*.json')) if not p.name.startswith('_') and (r := _read(p)) is not None]


def _order_needs_amend_ack(order):
    if order['state'] != 'claimed':
        return False
    amended_at = order.get('amended_at')
    if not amended_at:
        return False
    seen = order.get('amend_acked_at') or 0
    return amended_at > seen


def _has_pending_inbox(orders, events):
    return (any(o['state'] == 'open' or _order_needs_amend_ack(o) for o in orders)
            or any(e.get('status') == 'open' for e in events))


def latest_verified_receipt(root, state=None):
    """Pure read: return the most recent verified platform receipt across active orders."""
    state = phase(root) if state is None else state
    latest = None
    try:
        orders = _orders(root, state)
    except (ValueError, OSError):
        return None
    for o in orders:
        if o['state'] == 'cancelled':
            continue
        for r in o['receipts']:
            ev = r.get('evidence') or {}
            if r.get('stage') in PLATFORM and ev.get('sha256') and isinstance(r.get('at'), (int, float)):
                if latest is None or r['at'] > latest['at']:
                    latest = dict(r, order_id=o['id'])
    return latest


def snapshot(root, state=None, now=None, *, compact=False):
    """Pure read. Status shows the latest receipt per lane; list retains the full history."""
    state = phase(root) if state is None else state
    orders = _orders(root, state)
    events = _read_events(root, state)
    if compact:
        for o in orders:
            o['receipt_count'] = len(o['receipts'])
            o['receipts'] = list({r['lane']: r for r in o['receipts']}.values())
    now = time.time() if now is None else now
    active = state.get('last_status') == 'WORKING' and not (runtime(root) / 'PAUSED').exists()
    roster = read_json(runtime(root) / 'sessions.json', {}).get('roles', {}) if orders else {}
    worker = (roster.get('worker') or {}).get('session_id')
    res = {
        'orders': orders,
        'overdue': [o['id'] for o in orders if active and o['state'] == 'open' and now - o['offered_at'] >= REMIND_SECONDS],
        'needs_transfer': [o['id'] for o in orders if o['state'] == 'claimed' and worker and o['owner'] != worker],
    }
    if events:
        open_events = [e for e in events if e.get('status') == 'open']
        res['events'] = open_events if compact else events
        res['open_events'] = [e['key'] for e in open_events]
    return res


def notice(root, *, resume=False):
    """No side effects. Batch open orders, unacked amendments, and external events."""
    rt = runtime(root)
    if (rt / 'PAUSED').exists() or not (rt / 'work').is_dir():
        return None, ''
    if not resume and not (rt / 'work.pending').is_file():
        return None, ''
    st = phase(root)
    if st.get('last_status') != 'WORKING':
        return None, ''
    orders = _orders(root, st)
    events = _read_events(root, st)
    pending = [o for o in orders if o['state'] == 'open']
    amended = [o for o in orders if _order_needs_amend_ack(o)]
    open_events = [e for e in events if e.get('status') == 'open']
    active = [o for o in orders if o['state'] == 'claimed'] if resume else []
    if not pending and not amended and not open_events and not active:
        return None, ''
    now = time.time()
    key = [
        st.get('cycle'),
        [[o['id'], o['offered_at'], int(max(0, now - o['offered_at']) // REMIND_SECONDS)] for o in pending],
        [[o['id'], o.get('amended_revision', 0)] for o in amended],
        [[e['key'], e.get('updated_at', e.get('at'))] for e in open_events],
    ]
    cmd = shlex.join([os.path.join(SKILL, 'bin', 'rsearch-work'), 'list', str(root)])
    parts = [f'Work orders: run `{cmd}` for full goals, bounds, revisions, and existing receipts.']
    if pending:
        parts.append('Unclaimed orders: ' + ', '.join(o['id'] for o in pending[:8]) + '. Run `rsearch-work claim DIR ID`; delegate independent lanes to sub-workers without waiting on older work.')
    if amended:
        parts.append('Amended orders: ' + ', '.join(f"{o['id']}(r{o.get('amended_revision', 1)})" for o in amended[:8]) + '. Review updated bounds and continue (claim/report confirms automatically).')
    if open_events:
        preview = '; '.join(f"{e['key']}[{e['kind']}]: {e['summary'][:80]}" for e in open_events[:4])
        parts.append(f'External events ({len(open_events)}): {preview}. Verify and confirm via `rsearch-work ack-event DIR --key <KEY> --note "..."`.')
    if active:
        parts.append('Claimed orders (' + ', '.join(o['id'] for o in active[:8]) + '): verify owner and in-flight receipts; if session ID changed, ask Main to transfer explicitly rather than resubmitting.')
    return key, ' '.join(parts)


def _evidence(root, ref):
    ref = Path(_text(ref, 'evidence', 512))
    if ref.is_absolute() or '..' in ref.parts:
        raise RecordError('evidence must be a relative path to a receipt within the project')
    path = local_path(Path(root) / ref, file=True)
    if not path.is_file() or not 0 < path.stat().st_size <= 4 << 20:
        raise RecordError('evidence must be a nonempty project receipt of at most 4 MiB, not the payload itself')
    return {'path': str(ref), 'sha256': sha256_bytes(path.read_bytes())}


def _report(root, o, a, sid, now):
    lane = _key(a.lane or 'worker')
    if o.get('owner') != sid or o['state'] in ('open', 'cancelled'):
        raise RecordError('claim the active order first; a different owning session needs an explicit transfer')
    receipt = {'lane': lane, 'stage': a.stage, 'note': _text(a.note, 'note'), 'evidence': _evidence(root, a.evidence)}
    if a.stage == 'done' and not a.lane:
        receipt['closes_order'] = True
    if a.stage in PLATFORM or a.task_id or a.instance_id:
        receipt.update(task_id=_text(a.task_id, 'task-id', 200), instance_id=_text(a.instance_id, 'instance-id', 200))
    if any(all(r.get(k) == v for k, v in receipt.items()) for r in o['receipts']):
        return False
    if o['state'] == 'done':
        raise RecordError('order is already done; it cannot be reopened by a report')
    if a.lane and any(r['lane'] == lane and r['stage'] == 'done' for r in o['receipts']):
        raise RecordError('this lane is already done; reconcile before opening a different attempt')
    if a.stage in PLATFORM:
        prev = [r for r in o['receipts'] if r['lane'] == lane and r['stage'] in PLATFORM]
        if prev and (prev[-1]['task_id'], prev[-1]['instance_id']) != (a.task_id, a.instance_id):
            raise RecordError('different platform instance: reconcile it and use a distinct attempt lane')
        if prev and PLATFORM.index(a.stage) < PLATFORM.index(prev[-1]['stage']):
            raise RecordError('platform stage cannot move backwards for the same attempt')
    o['receipts'].append(dict(receipt, at=now, by=sid))
    if o.get('amended_at'):
        o['amend_acked_at'] = now
    if a.stage == 'done' and not a.lane:
        o['state'] = 'done'
    return True


def _transfer(root, o, a, now):
    reason, ev = _text(a.reason, 'reason'), _evidence(root, a.evidence)
    new = read_json(local_path(runtime(root) / 'sessions.json', file=True), {}).get('roles', {}).get('worker', {})
    successor = new.get('session_id')
    if not successor or new.get('retired') or 'pending_launch' in new or successor == a.from_session:
        raise RecordError('transfer requires a different enrolled primary Worker')
    record = dict(previous=a.from_session, successor=successor, reason=reason, evidence=ev)
    prior = o['transfers'][-1] if o['transfers'] else {}
    if all(prior.get(k) == v for k, v in record.items()):
        return False
    holder = o['owner'] or prior.get('successor')
    if o['state'] in ('done', 'cancelled') or not holder or holder != a.from_session:
        raise RecordError('transfer must name the exact previous owner of unfinished work')
    o['transfers'].append(dict(record, at=now))
    o.update(state='open', owner=None, offered_at=now)
    return True


def _amend(o, a, now):
    if o['state'] not in ('open', 'claimed'):
        raise RecordError(f"cannot amend order {o['id']} in state {o['state']!r}")
    reason = _text(a.reason, 'reason')
    updates = {}
    for field in ('goal', 'bounds', 'first'):
        val = getattr(a, field, None)
        if val is not None:
            updates[field] = _text(val, field)
    if not updates:
        raise RecordError('amend requires at least one of --goal, --bounds, or --first')
    diff = {k: {'from': o[k], 'to': v} for k, v in updates.items() if o[k] != v}
    if not diff:
        return False  # idempotent retry with identical spec
    revs = o.setdefault('revisions', [])
    rev_no = len(revs) + 1
    revs.append({'revision': rev_no, 'at': now, 'reason': reason, 'changes': diff})
    o.update(updates)
    o['amended_at'] = now
    o['amended_revision'] = rev_no
    return True


def _cancel(o, a, now):
    if o['state'] == 'done':
        raise RecordError(f"order {o['id']} is already done and cannot be cancelled")
    reason = _text(a.reason, 'reason')
    superseded_by = _key(a.superseded_by) if getattr(a, 'superseded_by', None) else None
    if (o['state'] == 'cancelled' and o.get('cancel_reason') == reason
            and o.get('superseded_by') == superseded_by):
        return False
    o.update(state='cancelled', cancelled_at=now, cancel_reason=reason)
    if superseded_by:
        o['superseded_by'] = superseded_by
    return True


def _post_event(root, st, a):
    role = os.environ.get('RSEARCH_ROLE', '')
    if role:
        raise RecordError(f'rsearch role {role!r} cannot post external events; use Main or an external monitor')
    key = _key(a.key)
    kind = _key(a.kind)
    summary = _text(a.summary, 'summary', 1000)
    lane = _key(a.lane) if a.lane else None
    order_id = _key(a.order) if a.order else None
    source = _text(a.source, 'source', 120) if a.source else 'external'
    ev = _evidence(root, a.evidence) if a.evidence else None

    rt = runtime(root)
    with record_lock(rt / 'work'):
        st = phase(root)
        cycle = st.get('cycle')
        if not gate(root)[0] or not isinstance(cycle, int) or (rt / 'PAUSED').exists():
            raise RecordError('work is paused or unlocked; event not accepted')
        orders = _orders(root, st)
        if order_id:
            target = next((o for o in orders if o['id'] == order_id), None)
            if target and target['state'] in ('done', 'cancelled'):
                return {'key': key, 'changed': False, 'ignored': True,
                        'reason': f"order {order_id} is already {target['state']}"}
        if lane:
            matching_orders = [o for o in orders if not order_id or o['id'] == order_id]
            active_lane = [o for o in matching_orders if o['state'] in ('open', 'claimed')]
            if matching_orders and not active_lane:
                return {'key': key, 'changed': False, 'ignored': True,
                        'reason': f'all orders for lane {lane} are already closed/cancelled'}
            if active_lane and all(any(r['lane'] == lane and r['stage'] == 'done' for r in o['receipts']) for o in active_lane):
                return {'key': key, 'changed': False, 'ignored': True,
                        'reason': f'lane {lane} is already done'}

        events = _read_events(root, st)
        now = time.time()
        existing = next((e for e in events if e['key'] == key), None)
        payload = {'key': key, 'kind': kind, 'summary': summary, 'lane': lane,
                   'order': order_id, 'source': source, 'evidence': ev}
        if existing and all(existing.get(k) == v for k, v in payload.items()):
            return dict(existing, changed=False, deduplicated=True)
        record = dict(payload, cycle=cycle, status='open', at=existing['at'] if existing else now, updated_at=now)
        if existing:
            events[events.index(existing)] = record
        else:
            events.append(record)
        write_text(local_path(rt / 'work.pending', file=True), 'pending\n', sync=True)
        write_text(_events_path(root, st), json.dumps(events, ensure_ascii=False, indent=1) + '\n', sync=True)
        return dict(record, changed=True, deduplicated=False)


def _ack_event(root, a):
    sid = primary_session(root)
    key = _key(a.key)
    note = _text(a.note, 'note', 1000)
    rt = runtime(root)
    with record_lock(rt / 'work'):
        st = phase(root)
        events = _read_events(root, st)
        target = next((e for e in events if e['key'] == key), None)
        if target is None:
            raise RecordError(f'unknown event {key} in this goal cycle')
        changed = target.get('status') != 'acked' or target.get('ack_note') != note
        if changed:
            target.update(status='acked', acked_at=time.time(), acked_by=sid, ack_note=note)
            write_text(_events_path(root, st), json.dumps(events, ensure_ascii=False, indent=1) + '\n', sync=True)
            orders = _orders(root, st)
            if not _has_pending_inbox(orders, events):
                local_path(rt / 'work.pending', file=True).unlink(missing_ok=True)
        return dict(target, changed=changed)


def change(root, a):
    if a.cmd == 'event':
        return _post_event(root, phase(root), a)
    if a.cmd == 'ack-event':
        return _ack_event(root, a)

    rt = runtime(root)
    key = _key(a.id)
    main_ops = ('offer', 'transfer', 'amend', 'cancel')
    if a.cmd in main_ops:
        _require_main(root, f'{a.cmd} execution orders')
    else:
        primary_session(root)

    fence = nullcontext() if a.cmd in ('offer', 'amend', 'cancel') else record_lock(rt, 'sessions.lock', blocking=False)
    with fence, record_lock(rt / 'work'):
        st = phase(root)
        cycle, status = st.get('cycle'), st.get('last_status')
        allowed_phases = ('WORKING', 'WAITING', 'STALLED', 'REVIEW') if a.cmd in ('report', 'cancel') else ('WORKING',)
        if not gate(root)[0] or not isinstance(cycle, int) or (rt / 'PAUSED').exists() or status not in allowed_phases:
            raise RecordError('work is paused, unlocked or outside the allowed phase; nothing dispatched')
        path = _folder(root, st) / (key + '.json')
        o = _read(path)
        now = time.time()
        changed = False
        if a.cmd == 'offer':
            spec = {k: _text(getattr(a, k), k) for k in ('goal', 'bounds', 'first')}
            if o is None:
                o = dict(id=key, cycle=cycle, **spec, state='open', owner=None, offered_at=now, receipts=[], transfers=[])
                changed = True
            elif any(o[k] != v for k, v in spec.items()):
                raise RecordError('ID already used for a different order; use `rsearch-work amend` to update it')
        elif o is None:
            raise RecordError(f'unknown order {key} in this goal cycle')
        elif a.cmd == 'transfer':
            changed = _transfer(root, o, a, now)
        elif a.cmd == 'amend':
            changed = _amend(o, a, now)
        elif a.cmd == 'cancel':
            changed = _cancel(o, a, now)
        else:
            sid = primary_session(root)
            if a.cmd == 'claim':
                if o['state'] == 'open':
                    if o['transfers'] and o['transfers'][-1]['successor'] != sid:
                        raise RecordError('the named successor changed before pickup; reconcile and transfer again')
                    o.update(state='claimed', owner=sid, claimed_at=now)
                    if o.get('amended_at'):
                        o['amend_acked_at'] = now
                    changed = True
                elif o['state'] == 'claimed' and o['owner'] == sid and _order_needs_amend_ack(o):
                    o['amend_acked_at'] = now
                    changed = True
                elif o['owner'] != sid:
                    raise RecordError('another session owns this order; Main must reconcile before transfer')
            else:
                changed = _report(root, o, a, sid, now)
        if changed:
            hint = local_path(rt / 'work.pending', file=True)
            needs_hint = o['state'] == 'open' or _order_needs_amend_ack(o)
            if needs_hint:
                write_text(hint, 'pending\n', sync=True)
            write_text(path, json.dumps(o, ensure_ascii=False, indent=1) + '\n', sync=True)
            if not needs_hint and not _has_pending_inbox(_orders(root, st), _read_events(root, st)):
                hint.unlink(missing_ok=True)
        return dict(o, changed=changed)


def main(argv=None):
    p = argparse.ArgumentParser(prog='rsearch-work', description='Execution orders & external events. No IPC or job calls.')
    sub = p.add_subparsers(dest='cmd', required=True)
    for cmd in ('offer', 'list', 'claim', 'report', 'transfer', 'amend', 'cancel', 'event', 'ack-event'):
        s = sub.add_parser(cmd)
        s.add_argument('root', type=Path)
        s.add_argument('--json', action='store_true')
        if cmd in ('offer', 'claim', 'report', 'transfer', 'amend', 'cancel'):
            s.add_argument('id', help='stable ID for this request, reused on retry')
        if cmd == 'offer':
            for k in ('goal', 'bounds', 'first'):
                s.add_argument('--' + k, required=True)
        if cmd == 'amend':
            for k in ('goal', 'bounds', 'first'):
                s.add_argument('--' + k)
            s.add_argument('--reason', required=True)
        if cmd == 'cancel':
            s.add_argument('--reason', required=True)
            s.add_argument('--superseded-by')
        if cmd == 'report':
            s.add_argument('--stage', choices=STAGES, required=True)
            s.add_argument('--note', required=True)
            for k in ('lane', 'task-id', 'instance-id'):
                s.add_argument('--' + k)
        if cmd == 'transfer':
            s.add_argument('--from-session', required=True)
            s.add_argument('--reason', required=True)
        if cmd in ('report', 'transfer'):
            s.add_argument('--evidence', required=True)
        if cmd == 'event':
            s.add_argument('--key', required=True, help='stable deduplication key')
            s.add_argument('--kind', required=True, help='event category, e.g. gpu-idle, alert, waiver')
            s.add_argument('--summary', required=True)
            s.add_argument('--lane')
            s.add_argument('--order')
            s.add_argument('--source')
            s.add_argument('--evidence')
        if cmd == 'ack-event':
            s.add_argument('--key', required=True)
            s.add_argument('--note', required=True)

    a = p.parse_args(argv)
    root = a.root.resolve()
    try:
        if not root.is_dir():
            raise RecordError('not a project directory')
        out = snapshot(root) if a.cmd == 'list' else change(root, a)
        if a.cmd in ('claim', 'report', 'ack-event'):
            try:
                _, hint = notice(root)
            except (ValueError, OSError, TypeError, KeyError):
                hint = 'Read rsearch-work list DIR before waiting; the inbox could not be inspected.'
            if hint:
                out['inbox_notice'] = hint
            elif a.cmd == 'claim' and out['changed']:
                out['next_action'] = 'Delegate independent work with a stable lane name; keep primary responsive to new orders.'
        print(json.dumps(out, ensure_ascii=False, indent=None if a.json else 2))
        return 0
    except (ValueError, OSError) as exc:
        print(f'rsearch-work: {exc}', file=sys.stderr)
        return 2
