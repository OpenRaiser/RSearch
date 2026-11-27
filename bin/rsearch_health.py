"""Run health, separate from acceptance. One clock per locked output, never per message/process.

Acceptance owns state.json; the sampler owns a separate snapshot so even a slow acceptance
check cannot delay failure detection. Rendering health never runs a check or changes a clock.
"""
import fcntl
import json
import os
import time
from contextlib import contextmanager

from rsearch_io import read_json, read_text, sha256_text, write_text
from rsearch_lib import control_dir, finite_number, gate, run_home

NO_OUTPUT_SECONDS = 3600
REPAIR_SECONDS = 15 * 60
PROBE_TIMEOUT = 5
FALLBACK_SAMPLE_SECONDS = 600
DEFAULT_GUARD_INTERVAL = 300
ALERT_FILE = 'watchdog-alert.json'
_MAX_TRACKED_KEYS = 64


def _trim_dict(mapping, limit=_MAX_TRACKED_KEYS):
    while len(mapping) > limit:
        mapping.pop(next(iter(mapping)))


def track_lanes(state, krs, at):
    """Explicit signals select the outputs to monitor. Old goals retain per-KR fallback."""
    explicit = any(kr.get('signal') and not kr['closed'] for kr in krs)
    prior = state.get('lanes', {})
    lanes = {}
    for kr in krs:
        if kr['closed'] or (explicit and not kr.get('signal')):
            continue
        key = kr['id']
        contract = [kr.get('signal') or kr['check'], kr['target'], bool(kr.get('signal'))]
        lane = prior.get(key, {})
        if lane.get('contract') != contract:
            start = at if 'lanes' in state else state.get('cycle_start', at)
            lane = {'contract': contract, 'since': start, 'best': None, 'sampled_at': None, 'value': None, 'detail': ''}
        lane.update(title=kr['text'], wait=kr['wait'], met=lane.get('met', False))
        lanes[key] = lane
    state['lanes'] = lanes
    return lanes


def track_guards(state, guards, at):
    """Track continuous operational SLA guards separately from terminal KRs."""
    prior = state.get('guards', {})
    tracked = {}
    for g in guards or ():
        if g.get('closed'):
            continue
        key = g['id']
        contract = [g['check'], g.get('target'), g.get('severity', 'alarm'), g.get('interval', DEFAULT_GUARD_INTERVAL)]
        rec = prior.get(key, {})
        if rec.get('contract') != contract:
            rec = {'contract': contract, 'sampled_at': None, 'value': None, 'met': True,
                   'breach_since': None, 'detail': ''}
        rec.update(title=g['text'], target=g.get('target'), severity=g.get('severity', 'alarm'),
                   interval=g.get('interval', DEFAULT_GUARD_INTERVAL))
        tracked[key] = rec
    if tracked or 'guards' in state:
        state['guards'] = tracked
    return tracked


def observe_guard(rec, value, met, detail, at):
    rec.update(value=value, met=bool(met), detail=(detail or '')[:360], sampled_at=at)
    if met:
        rec['breach_since'] = None
    elif rec.get('breach_since') is None:
        rec['breach_since'] = at


def observe(lane, value, detail, at, improved, *, met=False, touch_since=False):
    """Only real forward progress (or first attainment) resets the lane's quiet clock.
    The first reading is a baseline, not proof that the value changed just now.
    """
    best = lane['best']
    if improved or (met and not lane['met']):
        if best is not None or met:
            lane['since'] = at
        lane['best'] = value
    elif touch_since:
        lane['since'] = at
    lane.update(value=value, detail=detail, sampled_at=at)


def _fault_cleared(fault, phase, attempt, scope, when, value, advanced):
    """Clear a fault on a newer replacement attempt, a newer running/succeeded transition,
    same-attempt completion, or strictly higher verified output in the same scope."""
    newer = when is not None and when > fault['since']
    if phase in ('queued', 'running', 'succeeded') and attempt != fault['attempt'] and newer:
        return True
    if phase in ('running', 'succeeded') and (newer or (phase == 'succeeded' and attempt == fault['attempt'])):
        return True
    same_scope = scope == fault.get('scope', '')
    return same_scope and (advanced or (value is not None and fault.get('value') is not None and value > fault['value']))


def _parse_waiting_on(raw):
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else (list(raw) if isinstance(raw, list) else [])
    return [x.strip() for x in items if isinstance(x, str) and x.strip()][:8]


def apply_signal(lane, line, detail, at, code):
    """Apply a locked probe's counter or structured execution receipt to a lane."""
    try:
        if code:
            raise ValueError('timeout' if code == 124 else f'exit {code}')
        data = json.loads(line) if line.startswith('{') else {'count': line}

        def field(key):
            v = data.get(key)
            return v.strip()[:360] if isinstance(v, str) else ''

        phase = data.get('state', 'observed')
        if phase not in ('observed', 'queued', 'running', 'succeeded', 'failed', 'blocked', 'unknown'):
            raise ValueError('unknown execution state')
        value = finite_number(data.get('count'))
        unknown = 'count' in data and data['count'] is None and bool(field('detail'))
        if (value is None and not unknown) or (value is not None and (value < 0 or phase == 'unknown')):
            raise ValueError('signal needs a nonnegative count or an explained unknown (count: null)')
        attempt, receipt = field('attempt'), field('evidence')
        if phase not in ('observed', 'unknown') and not (attempt and receipt):
            raise ValueError('execution state needs attempt and evidence')
        metrics = data.get('metrics', {})
        if not isinstance(metrics, dict) or len(metrics) > 32 or any(
            len(k) > 80 or (v is not None and (finite_number(v) is None or float(v) < 0)) for k, v in metrics.items()
        ):
            raise ValueError('metrics must be named nonnegative counts or null')
        waiting_on = _parse_waiting_on(data.get('waiting_on'))
    except (TypeError, ValueError) as exc:
        lane.update(sampled_at=at, value=None, execution='unknown', source='', metrics={}, invalid=True,
                    detail=(detail or str(exc))[:360])
        lane.setdefault('unknown_since', at)
        return False

    # Receipt time is the platform transition time, never the time a JSON file was rewritten.
    when = finite_number(data.get('since'))
    when = when if when is not None and 0 < when <= at else None
    if when is not None and when < lane.get('last_receipt_at', 0):
        return False

    scope = field('scope')
    if scope != lane.get('scope', ''):
        marks = lane.setdefault('scope_bests', {})
        marks[lane.get('scope', '')] = lane['best']
        lane['best'] = marks.get(scope)

    lane.update(stage=field('stage'), scope=scope, metrics=metrics, execution=phase, source=receipt,
                waiting_on=waiting_on, invalid=False)
    old = lane['best']
    value_advanced = value is not None and old is not None and value > old

    # Per-attempt high-water mark so multi-arm runs (e.g. arm 2 stepping 0->10 after arm 1 reached 172)
    # count as real forward output without turning a queued 0-step restart into false progress.
    attempt_advanced = False
    if attempt and value is not None:
        abests = lane.setdefault('attempt_bests', {})
        akey = f'{scope}\0{attempt}'
        prev_a = abests.get(akey)
        if prev_a is not None and value > prev_a:
            attempt_advanced = True
        abests[akey] = max(prev_a, value) if prev_a is not None else value
        _trim_dict(abests)

    # Per-metric high-water marks so multi-stage counters (e.g. judged rising after inferred plateaus) advance.
    metric_advanced = False
    if metrics:
        mbests = lane.setdefault('metric_bests', {})
        for mk, mv in metrics.items():
            mval = finite_number(mv)
            if mval is None:
                continue
            mkey = f'{scope}\0{attempt}\0{mk}'
            prev_m = mbests.get(mkey)
            if prev_m is not None and mval > prev_m:
                metric_advanced = True
            mbests[mkey] = max(prev_m, mval) if prev_m is not None else mval
        _trim_dict(mbests)

    advanced = value_advanced or attempt_advanced or metric_advanced
    observe(lane, value, field('detail') or detail, at,
            value is not None and (old is None or value_advanced),
            touch_since=advanced)
    if value is None:
        lane.setdefault('unknown_since', at)
    else:
        lane.pop('unknown_since', None)

    fault = lane.get('fault')
    if phase in ('failed', 'blocked'):
        since = when or at
        if fault and fault['attempt'] == attempt and fault['state'] == phase:
            since = fault['since']
        lane['fault'] = dict(state=phase, since=since, attempt=attempt, scope=scope, value=value,
                             evidence=receipt, detail=field('detail') or detail or 'see raw receipt')
        lane['last_receipt_at'] = since
    elif fault:
        if _fault_cleared(fault, phase, attempt, scope, when, value, advanced):
            lane.pop('fault')
            lane['last_receipt_at'] = when or at
    elif phase != 'observed' and when is not None:
        lane['last_receipt_at'] = when
    if attempt:
        lane['attempt'] = attempt
    return advanced


def snapshot_path(root):
    return os.path.join(run_home(root), 'output-health.json')


def observed_state(root, state, snap=None):
    """Overlay independent probe results on the last gate check for the same cycle."""
    if snap is None:
        snap = read_json(snapshot_path(root), {})
    if not snap or snap.get('cycle') != state.get('cycle'):
        return state
    current = dict(state)
    saved = snap.get('lanes', {})
    base = state.get('lanes', saved if snap.get('version') == gate(root)[1] else {})
    lanes = dict(base)
    gap = max(0, state.get('cycle_start', 0) - snap['cycle_start'])
    for key, lane in base.items():
        sample = saved.get(key)
        if not sample or sample['contract'] != lane['contract']:
            continue
        if not lane['contract'][2] and (lane['sampled_at'] or 0) > (sample['sampled_at'] or 0):
            continue
        since = sample['since'] + min(gap, max(0., state.get('clock_at', 0) - sample['since']))
        lanes[key] = dict(sample, since=max(lane['since'], since), met=lane['met'] if lane['contract'][2] else sample['met'])
    current.update(lanes=lanes, alerted=snap.get('alerted', {}), watchdog_checked_at=snap.get('checked_at'))

    saved_guards = snap.get('guards', {})
    if saved_guards or state.get('guards'):
        base_g = state.get('guards', saved_guards if snap.get('version') == gate(root)[1] else {})
        guards = dict(base_g)
        for key, rec in base_g.items():
            sample = saved_guards.get(key)
            if sample and sample.get('contract') == rec.get('contract') and (sample.get('sampled_at') or 0) >= (rec.get('sampled_at') or 0):
                guards[key] = dict(sample)
        current['guards'] = guards

    latest = snap.get('latest_signal') or {}
    if latest.get('at', 0) > (state.get('real_progress') or {}).get('at', 0):
        current['real_progress'] = latest
        if latest['at'] > (state.get('progress') or {}).get('at', 0):
            current['progress'] = latest
    return current


def _upstream_healthy(lane, raw_lanes, at):
    deps = lane.get('waiting_on') or ()
    if not deps:
        return False
    for dep in deps:
        up = raw_lanes.get(dep)
        if not up or up.get('met'):
            continue
        if up.get('execution') == 'unknown' or up.get('fault') or up.get('unknown_since') is not None:
            continue
        if max(0., at - up['since']) < NO_OUTPUT_SECONDS:
            return True
    return False


def health(state, *, paused=False, at=None):
    at = time.time() if at is None else at
    phase = state.get('last_status')
    inactive = 'PAUSED' if paused else (phase if phase in ('DONE', 'REVIEW') else None)
    raw_lanes = state.get('lanes', {})
    lanes, guards, alerts = {}, {}, []
    for key, lane in raw_lanes.items():
        age = max(0., at - lane['since'])
        fault = lane.get('fault') or {}
        reason = None
        waiting_upstream = False
        if not inactive and not lane['met']:
            if lane.get('execution') == 'unknown':
                reason = 'SIGNAL_UNKNOWN'
            elif fault.get('state') == 'blocked':
                reason = 'BLOCKED'
            elif fault:
                reason = 'REPAIR_OVERDUE' if at - fault['since'] >= REPAIR_SECONDS else 'REPAIR_REQUIRED'
            elif lane.get('unknown_since') is not None:
                reason = 'SIGNAL_UNKNOWN'
            elif age >= NO_OUTPUT_SECONDS:
                if _upstream_healthy(lane, raw_lanes, at):
                    waiting_upstream = True
                else:
                    reason = 'NO_OUTPUT'
        source = {} if reason == 'SIGNAL_UNKNOWN' else fault
        item = dict(kr=key, title=lane['title'], value=lane['value'], sampled_at=lane['sampled_at'],
                    execution=lane.get('execution'), stage=lane.get('stage'), metrics=lane.get('metrics', {}),
                    attempt=source.get('attempt') or lane.get('attempt'), receipt_at=lane.get('last_receipt_at'),
                    quiet_minutes=round(age / 60, 1), detail=source.get('detail') or lane['detail'],
                    evidence=source.get('evidence') or lane.get('source') or f'.rsearch/evidence/{key}.watch.txt',
                    state=reason or ('MET' if lane['met'] else ('WAITING_UPSTREAM' if waiting_upstream else 'PENDING')))
        if lane.get('waiting_on'):
            item['waiting_on'] = list(lane['waiting_on'])
        lanes[key] = item
        if reason:
            owner = 'advisor' if lane['wait'] or reason == 'BLOCKED' else 'worker'
            action = {'BLOCKED': 'Pause only the blocked operation, record the dependency and recheck time, and continue other lanes.',
                      'SIGNAL_UNKNOWN': 'Check the raw receipt first; missing evidence is not zero output and does not authorize resubmission.',
                      'NO_OUTPUT': 'Check the active attempt and its output; do not duplicate a queued or running job.'}.get(reason,
                      'Check the latest attempt receipt; repair within authorized scope if needed. 15 minutes is a recheck deadline, not a retry command.')
            since = lane['unknown_since'] if reason == 'SIGNAL_UNKNOWN' else fault.get('since', lane['since'])
            family = 'REPAIR' if reason.startswith('REPAIR_') else reason
            signature = json.dumps([state.get('cycle'), key, lane['contract'], family, since, item['attempt']], ensure_ascii=False)
            token = f"{key}-" + sha256_text(signature)[:16]
            alerts.append(dict(id=token, kr=key, reason=reason, since=since, attempt=item['attempt'],
                               opened_at=since + NO_OUTPUT_SECONDS if reason == 'NO_OUTPUT' else since,
                               deadline_at=since + REPAIR_SECONDS if reason.startswith('REPAIR_') else None,
                               title=lane['title'], value=lane['value'], detail=item['detail'] or 'no error text; inspect receipt',
                               evidence=item['evidence'], owner=owner, next_action=action))

    for key, rec in state.get('guards', {}).items():
        breached = not inactive and rec.get('sampled_at') is not None and not rec.get('met', True)
        severity = rec.get('severity', 'alarm')
        g_item = dict(guard=key, title=rec.get('title', ''), value=rec.get('value'), target=rec.get('target'),
                      sampled_at=rec.get('sampled_at'), severity=severity, detail=rec.get('detail', ''),
                      evidence=f'.rsearch/evidence/{key}.txt',
                      state=('GUARD_BREACH' if breached else ('OK' if rec.get('sampled_at') is not None else 'PENDING')))
        guards[key] = g_item
        if breached and severity == 'alarm':
            since = rec.get('breach_since') or at
            signature = json.dumps([state.get('cycle'), key, rec['contract'], 'GUARD_BREACH', since], ensure_ascii=False)
            token = f"{key}-" + sha256_text(signature)[:16]
            alerts.append(dict(id=token, kr=key, reason='GUARD_BREACH', since=since, attempt=None,
                               opened_at=since, deadline_at=since + REPAIR_SECONDS,
                               title=rec.get('title', key), value=rec.get('value'),
                               detail=rec.get('detail') or f"target {rec.get('target') or 'exit 0'} not met",
                               evidence=g_item['evidence'], owner='worker',
                               next_action='Operational SLA guard breached: investigate resource, freshness, or threshold health and restore it.'))

    severity_order = ('REPAIR_OVERDUE', 'REPAIR_REQUIRED', 'GUARD_BREACH', 'BLOCKED', 'SIGNAL_UNKNOWN', 'NO_OUTPUT')
    overall = next((r for r in severity_order if any(a['reason'] == r for a in alerts)),
                   'OK' if (lanes or guards) else 'UNKNOWN')
    result = {'state': inactive or overall, 'lanes': lanes, 'alerts': alerts}
    if guards:
        result['guards'] = guards
    return result


def incident_id(a):
    return [a['reason'], a['since'], a['attempt']]


def alert_text(alerts):
    lines = []
    for a in alerts:
        text = (f"{a['reason']} {a['kr']} {a['title']}: {a['value']!s}; {a['detail']} "
                f"[{a['evidence']}] → {a['owner']}: {a['next_action']} (incident {a.get('id', 'refresh --status')})")
        handoff = a.get('handoff')
        if handoff:
            deadline = time.strftime('%H:%M:%S %z', time.localtime(handoff['due_at']))
            text += f"; handoff={handoff['state']}, by={handoff.get('by', 'unassigned')}, recheck={deadline}"
            if handoff.get('note'):
                text += ': ' + handoff['note']
        lines.append(text)
    return '\n'.join(lines)


def record_alerts(root, state, report, event):
    """Persist an incident across restarts. Growing logs and repeated polls do not re-page.
    Keep the current diagnostic fresh without advancing its incident identity.
    """
    active = {a['kr']: incident_id(a) for a in report['alerts']}
    prior = state.get('alerted', {})
    path = os.path.join(control_dir(root), 'runtime', ALERT_FILE)
    if active or prior or os.path.isfile(path):
        text = json.dumps(report['alerts'], ensure_ascii=False) if active else ''
        if read_text(path) != text:
            write_text(path, text)
    for a in report['alerts']:
        if prior.get(a['kr']) != active[a['kr']]:
            event(root, a['reason'], alert_text([a]))
    for key in prior.keys() - active.keys():
        event(root, 'watch-cleared', key + ' ' + report['state'])
    state['alerted'] = active


def deliver_alert(root, data, alerts, work=(None, '')):
    """PostToolUse: coalesce incident and work hints per session; delivery is never a claim."""
    rt = os.path.join(control_dir(root), 'runtime')
    try:
        batch, notice = work
        if not alerts and not notice:
            return 0
        ident = json.dumps([[(a['kr'], incident_id(a)) for a in alerts], batch], sort_keys=True)
        sid = str(data.get('session_id') or os.environ.get('RSEARCH_ROLE', 'session'))
        name = 'alert-seen-' + sha256_text(sid)[:24]
        with open(os.path.join(rt, name), 'a+', encoding='utf-8') as marker:
            fcntl.flock(marker, fcntl.LOCK_EX)
            marker.seek(0)
            if marker.read() == ident:
                return 0
            marker.seek(0)
            marker.truncate()
            marker.write(ident)
        context = '\n'.join(s for s in (notice, alert_text(alerts) if alerts else '') if s)
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PostToolUse',
                         'additionalContext': 'rsearch watch (advisory only):\n' + context}}, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError):
        pass  # The durable alert is also available to --status and the observer; never break a tool call.
    return 0


def poll_seconds():
    seconds = finite_number(os.environ.get('RSEARCH_POLL', '60'))
    if seconds is None or not 0 < seconds <= 3600:
        raise ValueError('RSEARCH_POLL must be positive and at most 3600 seconds')
    return max(.05, seconds)


@contextmanager
def watcher_lease(runtime, *, create, name='watchdog.lock'):
    """One local supervisor per project; the OS releases its lease even on SIGKILL.
    When starting a detached supervisor, pass this locked descriptor to the child.
    """
    path = os.path.join(runtime, name)
    if not create and not os.path.isfile(path):
        yield None
        return
    if create:
        os.makedirs(runtime, exist_ok=True)
    mode = 'a+' if create else 'r'
    access = fcntl.LOCK_EX if create else fcntl.LOCK_SH
    # Serialize a start against read-only liveness probes. Without this short turn lock a
    # status reader could momentarily hold the lease and be mistaken for a running daemon.
    turn_path = path + '.start'
    if not create and not os.path.isfile(turn_path):
        yield None
        return
    with open(turn_path, mode) as turn:
        fcntl.flock(turn, access)
        with open(path, mode) as handle:
            try:
                fcntl.flock(handle, access | fcntl.LOCK_NB)
            except BlockingIOError:
                yield None
            else:
                yield handle
            # Close, not LOCK_UN: a new child may share this locked open file description.


def watcher_live(runtime, name='watchdog.lock'):
    if not os.path.isfile(os.path.join(runtime, name)):
        return False
    with watcher_lease(runtime, create=False, name=name) as lease:
        return lease is None
