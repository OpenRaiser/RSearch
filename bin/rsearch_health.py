"""Track output independently for each monitored KR. Acceptance remains the gate's decision."""
import fcntl
import hashlib
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from rsearch_io import read_json, read_text, write_text
from rsearch_lib import control_dir, finite_number, gate, run_home

NO_OUTPUT_SECONDS = 3600
REPAIR_SECONDS = 900
PROBE_TIMEOUT = 5
FALLBACK_SAMPLE_SECONDS = 600
ALERT_FILE = 'watchdog-alert.json'
EXECUTIONS = {'observed', 'queued', 'running', 'succeeded', 'failed', 'blocked', 'unknown'}


def snapshot_path(root):
    return Path(run_home(root)) / 'output-health.json'


def read_snapshot(root):
    snap = read_json(snapshot_path(root), limit=4 << 20) or {}
    required = {'cycle', 'cycle_start', 'version', 'checked_at', 'lanes'}
    if required - snap.keys() or not isinstance(snap['lanes'], dict):
        return {}
    return snap


def track_lanes(state, krs, at):
    active = [kr for kr in krs if not kr['closed']]
    explicit = [kr for kr in active if kr['signal']]
    prior = state.get('lanes', {})
    lanes = {}
    for kr in explicit or active:
        contract = [kr['signal'] or kr['check'], kr['target'], bool(kr['signal'])]
        lane = prior.get(kr['id'], {})
        if lane.get('contract') != contract:
            start = at if 'lanes' in state else state.get('cycle_start', at)
            lane = dict(contract=contract, since=start, best=None, value=None, sampled_at=None, detail='', met=False)
        lane.update(title=kr['text'], wait=kr['wait'])
        lanes[kr['id']] = lane
    state['lanes'] = lanes
    return lanes


def observe(lane, value, detail, at, improved, *, met=False):
    if improved or (met and not lane['met']):
        if lane['best'] is not None or met:
            lane['since'] = at
        lane['best'] = value
    lane.update(value=value, detail=detail, sampled_at=at)


def parse_signal(line):
    data = json.loads(line) if line.startswith('{') else {'count': line}
    phase = data.get('state', 'observed')
    if phase not in EXECUTIONS:
        raise ValueError('unrecognized execution state')
    count = finite_number(data.get('count'))
    detail = str(data.get('detail') or '')[:360]
    unknown = 'count' in data and data['count'] is None and detail
    if (count is None and not unknown) or (count is not None and (count < 0 or phase == 'unknown')):
        raise ValueError('expected a nonnegative count, or null with a reason')
    fields = {}
    for key in ('attempt', 'evidence', 'stage', 'scope'):
        value = data.get(key)
        fields[key] = value.strip()[:360] if isinstance(value, str) else ''
    if phase not in ('observed', 'unknown') and not (fields['attempt'] and fields['evidence']):
        raise ValueError('execution state requires an attempt ID and an evidence reference')
    metrics = data.get('metrics', {})
    if not isinstance(metrics, dict) or len(metrics) > 32 or any(
            len(k) > 80 or (v is not None and (finite_number(v) is None or float(v) < 0)) for k, v in metrics.items()):
        raise ValueError('metrics must be named nonnegative numbers or null')
    return dict(fields, execution=phase, count=count, detail=detail, metrics=metrics, timestamp=finite_number(data.get('since')))


def unknown_reading(lane, reason, at):
    lane.update(execution='unknown', value=None, detail=reason[:360], sampled_at=at, evidence='', metrics={})
    lane.setdefault('unknown_since', at)


def resolved_fault(fault, data, when, advanced):
    phase = data['execution']
    same_attempt = data['attempt'] == fault['attempt']
    same_scope = data['scope'] == fault.get('scope', '')
    newer = when is not None and when > fault['since']
    if newer and phase in ('queued', 'running', 'succeeded') and not same_attempt:
        return True
    if not same_scope or (data['attempt'] and not same_attempt):
        return False
    if same_attempt and (phase == 'succeeded' or (phase == 'running' and newer)):
        return True
    baseline, value = fault.get('value'), data['count']
    increased = advanced or (value is not None and baseline is not None and value > baseline)
    return fault['state'] == 'failed' and phase in ('observed', 'running') and increased


def apply_signal(lane, data, at):
    timestamp, phase, attempt = data['timestamp'], data['execution'], data['attempt']
    when = timestamp if timestamp is not None and 0 < timestamp <= at else None
    if when is not None and when < lane.get('receipt_at', 0):
        return False
    scope, value = data['scope'], data['count']
    if scope != lane.get('scope', ''):
        bests = lane.setdefault('scope_bests', {})
        bests[lane.get('scope', '')] = lane['best']
        lane['best'] = bests.get(scope)
    best = lane['best']
    advanced = value is not None and best is not None and value > best
    observe(lane, value, data['detail'], at, value is not None and (best is None or advanced))
    lane.update({k: data[k] for k in ('scope', 'stage', 'execution', 'evidence', 'metrics')})
    if value is None:
        lane.setdefault('unknown_since', at)
    else:
        lane.pop('unknown_since', None)
    fault = lane.get('fault') or {}
    if phase in ('failed', 'blocked'):
        same = (fault.get('attempt'), fault.get('state')) == (attempt, phase)
        start = fault['since'] if same else when or at
        lane['fault'] = dict(state=phase, since=start, attempt=attempt, scope=scope, value=value,
                             evidence=data['evidence'], detail=data['detail'])
        lane['receipt_at'] = start
    elif fault:
        if resolved_fault(fault, data, when, advanced):
            lane.pop('fault')
            lane['receipt_at'] = when or at
    elif when is not None and phase != 'observed':
        lane['receipt_at'] = when
    if attempt:
        lane['attempt'] = attempt
    return advanced


def observed_state(root, state, *, snapshot=None):
    """Overlay the sampler's snapshot without overwriting newer acceptance results."""
    snap = read_snapshot(root) if snapshot is None else snapshot
    if not snap or snap.get('cycle') != state.get('cycle'):
        return state
    saved = snap['lanes']
    base = state.get('lanes', saved if snap['version'] == gate(root)[1] else {})
    lanes = dict(base)
    gap = max(0, state.get('cycle_start', 0) - snap['cycle_start'])
    for key, lane in base.items():
        sample = saved.get(key)
        if not sample or sample['contract'] != lane['contract']:
            continue
        if not lane['contract'][2] and (lane['sampled_at'] or 0) > (sample['sampled_at'] or 0):
            continue
        since = sample['since'] + min(gap, max(0, state.get('clock_at', 0) - sample['since']))
        lanes[key] = dict(sample, since=max(lane['since'], since), met=lane['met'] if lane['contract'][2] else sample['met'])
    result = dict(state, lanes=lanes, alerted=snap.get('alerted', {}), watchdog_checked_at=snap['checked_at'])
    latest = snap.get('latest_signal') or {}
    for key in ('real_progress', 'progress'):
        if latest.get('at', 0) > (result.get(key) or {}).get('at', 0):
            result[key] = latest
    return result


ACTIONS = {
    'SIGNAL_UNKNOWN': 'Check the receipt source. Missing evidence is not a reason to resubmit.',
    'BLOCKED': 'Record the dependency and recheck time. Continue unaffected work.',
    'NO_OUTPUT': 'Check the current attempt and its output. Do not duplicate a queued or running job.',
    'REPAIR_REQUIRED': 'Inspect the current failure and diagnose it within the authorized scope.',
    'REPAIR_OVERDUE': 'Check the current attempt, the responder and any replacement receipt before retrying.',
}


def issue(lane, now):
    if lane.get('execution') == 'unknown':
        return 'SIGNAL_UNKNOWN'
    fault = lane.get('fault')
    if fault:
        if fault['state'] == 'blocked':
            return 'BLOCKED'
        return 'REPAIR_OVERDUE' if now - fault['since'] >= REPAIR_SECONDS else 'REPAIR_REQUIRED'
    if 'unknown_since' in lane:
        return 'SIGNAL_UNKNOWN'
    if now - lane['since'] >= NO_OUTPUT_SECONDS:
        return 'NO_OUTPUT'
    return None


def health(state, *, paused=False, at=None):
    at = time.time() if at is None else at
    inactive = 'PAUSED' if paused else state.get('last_status')
    inactive = inactive if inactive in ('PAUSED', 'DONE', 'REVIEW') else None
    alerts, lanes = [], {}
    for key, lane in state.get('lanes', {}).items():
        reason = None if inactive or lane['met'] else issue(lane, at)
        fault = {} if reason == 'SIGNAL_UNKNOWN' else lane.get('fault', {})
        item = {k: lane.get(k) for k in ('title', 'value', 'sampled_at', 'execution', 'stage', 'receipt_at')}
        item.update(kr=key, metrics=lane.get('metrics', {}), attempt=fault.get('attempt') or lane.get('attempt'),
                    state=reason or ('MET' if lane['met'] else 'PENDING'), detail=fault.get('detail') or lane['detail'],
                    evidence=fault.get('evidence') or lane.get('evidence') or f'.rsearch/evidence/{key}.watch.txt',
                    quiet_minutes=round(max(0, at - lane['since']) / 60, 1))
        lanes[key] = item
        if reason:
            since = lane['unknown_since'] if reason == 'SIGNAL_UNKNOWN' else fault.get('since', lane['since'])
            family = 'REPAIR' if reason.startswith('REPAIR_') else reason
            signature = json.dumps([state.get('cycle'), key, lane['contract'], family, since, item['attempt']])
            token = key + '-' + hashlib.sha256(signature.encode()).hexdigest()[:16]
            alerts.append(dict(item, id=token, reason=reason, since=since, next_action=ACTIONS[reason],
                               opened_at=since + NO_OUTPUT_SECONDS if reason == 'NO_OUTPUT' else since,
                               deadline_at=since + REPAIR_SECONDS if family == 'REPAIR' else None,
                               owner='advisor' if lane['wait'] or reason == 'BLOCKED' else 'worker'))
    reasons = {a['reason'] for a in alerts}
    priority = ('REPAIR_OVERDUE', 'REPAIR_REQUIRED', 'BLOCKED', 'SIGNAL_UNKNOWN', 'NO_OUTPUT')
    overall = next((r for r in priority if r in reasons), 'OK' if lanes else 'UNKNOWN')
    return dict(state=inactive or overall, lanes=lanes, alerts=alerts)


def alert_text(alerts):
    lines = []
    for a in alerts:
        value = 'unknown' if a['value'] is None else a['value']
        text = (f"{a['reason']} {a['kr']} ({a['id']}, output={value}): {a['detail'] or a['title']} "
                f"[{a['evidence']}]. {a['next_action']}")
        if h := a.get('handoff'):
            if h['state'] == 'UNKNOWN':
                text += ' Cannot read the handoff record; verify ownership before acting.'
            else:
                due = time.strftime('%H:%M %z', time.localtime(h['due_at']))
                owner = h.get('by', 'no responder yet')
                text += f" {h['state']}: {owner}; recheck {due}."
        lines.append(text)
    return '\n'.join(lines)


def record_alerts(root, state, report, event):
    prior = state.get('alerted', {})
    active = {a['kr']: [a['id'], a['reason']] for a in report['alerts']}
    path = Path(control_dir(root)) / 'runtime' / ALERT_FILE
    text = json.dumps(report['alerts'], ensure_ascii=False) if active else ''
    if read_text(path) != text:
        write_text(path, text)
    for a in report['alerts']:
        if prior.get(a['kr']) != active[a['kr']]:
            event(root, a['reason'], alert_text([a]))
    for key in prior.keys() - active.keys():
        event(root, 'watch-cleared', key)
    state['alerted'] = active


def poll_seconds():
    seconds = finite_number(os.environ.get('RSEARCH_POLL', '60'))
    if seconds is None or not 0 < seconds <= 3600:
        raise ValueError('RSEARCH_POLL must be positive and at most 3600 seconds')
    return max(.05, seconds)


@contextmanager
def watcher_lease(runtime, *, create, name='watchdog.lock'):
    """The start lock prevents a read-only liveness check from winning the launch race."""
    path = Path(runtime) / name
    turn = path.with_name(name + '.start')
    if not create and (not path.is_file() or not turn.is_file()):
        yield None
        return
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    mode = 'a+' if create else 'r'
    access = fcntl.LOCK_EX if create else fcntl.LOCK_SH
    with turn.open(mode) as guard, path.open(mode) as handle:
        fcntl.flock(guard, access)
        try:
            fcntl.flock(handle, access | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield handle  # closing the parent's fd must not unlock a lease inherited by the sampler


def watcher_live(runtime, name='watchdog.lock'):
    if not (Path(runtime) / (name + '.start')).is_file() or not (Path(runtime) / name).is_file():
        return False
    with watcher_lease(runtime, create=False, name=name) as lease:
        return lease is None
