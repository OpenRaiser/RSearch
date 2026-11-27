"""Human-readable and JSON dashboard summary for `rsearch-run DIR --summary`.
Pure read-only presentation layer over status/health/work/governance/STATUS.md data.
"""
import os
import re
import time

from rsearch_io import read_text
from rsearch_lib import document, gate

_TABLE_ROW = re.compile(r"^\|\s*(KR\d+|Guard\d+|G\d+)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|")


def _parse_status_rows(root):
    """Extract latest KR and Guard rows from STATUS.md without running any check."""
    krs, guards = [], []
    for line in read_text(document(root, "STATUS.md")).splitlines():
        m = _TABLE_ROW.match(line.strip())
        if not m:
            continue
        ident, title, cur, target, state = (s.replace("\\|", "|").strip() for s in m.groups())
        item = {"id": ident, "title": title, "value": cur, "target": target, "state": state}
        if ident.startswith("KR"):
            krs.append(item)
        else:
            guards.append(item)
    return krs, guards


def _latest_advice_headline(root):
    text = read_text(document(root, "ADVISOR.md")).strip()
    if not text:
        return None
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith("# ADVISOR") and not s.startswith("<!--"):
            return s[:160]
    return None


def _fmt_age(ts):
    if not isinstance(ts, (int, float)) or ts <= 0:
        return "-"
    mins = max(0.0, (time.time() - ts) / 60.0)
    return f"{mins:.0f}m ago" if mins < 120 else f"{mins / 60:.1f}h ago"


def build_summary(root, status_data, state):
    """Assemble a concise summary dict and human-friendly text lines."""
    _, version = gate(root)
    krs, guard_rows = _parse_status_rows(root)
    health_rep = status_data.get("health") or {}
    sessions = status_data.get("sessions") or {}
    gov = status_data.get("governance") or {}
    work = status_data.get("work") or {}
    watchdog = status_data.get("watchdog") or {}

    elapsed_h = None
    if state.get("cycle_start"):
        elapsed_h = round(max(0.0, (time.time() - float(state["cycle_start"])) / 3600.0), 1)

    orders = work.get("orders") if isinstance(work.get("orders"), list) else []
    active_orders = [o for o in orders if o.get("state") in ("open", "claimed")]
    events = work.get("events") if isinstance(work.get("events"), list) else []
    open_events = [e for e in events if e.get("status") == "open"]

    missing = status_data.get("missing_required_roles") or []
    unretired = status_data.get("unretired_done_subworkers") or []
    advice_head = _latest_advice_headline(root)

    summary = {
        "root": root,
        "status": status_data.get("status"),
        "paused": status_data.get("paused"),
        "locked": status_data.get("locked"),
        "gate_version": version,
        "cycle": state.get("cycle"),
        "elapsed_hours": elapsed_h,
        "output_health": health_rep.get("state"),
        "watchdog_live": watchdog.get("live"),
        "real_progress": status_data.get("last_real_progress"),
        "real_progress_quiet_minutes": status_data.get("real_progress_quiet_minutes"),
        "krs": krs,
        "guards": list((health_rep.get("guards") or {}).values()) or guard_rows,
        "alerts": health_rep.get("alerts") or [],
        "missing_required_roles": missing,
        "unretired_done_subworkers": unretired,
        "sessions": {
            role: {
                "live": info.get("live"),
                "state": info.get("state"),
                "quiet_minutes": info.get("quiet_minutes"),
                "retired": info.get("retired", False),
            }
            for role, info in sessions.items()
        },
        "active_orders": [
            {
                "id": o["id"],
                "state": o["state"],
                "revision": o.get("amended_revision", 0),
                "lanes": [
                    {"lane": r.get("lane"), "stage": r.get("stage"), "task_id": r.get("task_id"),
                     "note": str(r.get("note", ""))[:100], "at": r.get("at")}
                    for r in (o.get("receipts") or [])
                ],
            }
            for o in active_orders
        ],
        "open_events": open_events,
        "governance": {
            "rules_version": gov.get("rules_version"),
            "open_proposals": gov.get("open_proposals") or [],
            "stale_active_roles": gov.get("stale_active_roles") or [],
        },
        "latest_advice": advice_head,
    }

    lines = [
        f"=== rsearch summary: {os.path.basename(root)} ===",
        f"Path:    {root}",
        f"Phase:   {summary['status'] or 'UNCHECKED'}"
        f"{' [PAUSED]' if summary['paused'] else ''}"
        f" | Gate v{version or 0} / Cycle {summary['cycle'] or 0}"
        f"{f' | Elapsed {elapsed_h}h' if elapsed_h is not None else ''}",
        f"Health:  {summary['output_health']} | Watchdog: {'live' if summary['watchdog_live'] else 'DOWN'}"
        f" | Real progress: {(summary['real_progress'] or {}).get('what') or 'none'}"
        f" (quiet {summary['real_progress_quiet_minutes'] if summary['real_progress_quiet_minutes'] is not None else '?'}m)",
    ]

    if missing:
        lines.append(f"WARNING: missing live required roles -> {', '.join(missing)} (run --recover or --go)")
    if unretired:
        lines.append(f"Notice:  unretired finished sub-workers -> {', '.join(unretired)} (run --retire <slug>)")

    if krs:
        lines.append("")
        lines.append("KRs:")
        lanes = health_rep.get("lanes") or {}
        for kr in krs:
            lane = lanes.get(kr["id"]) or {}
            extra = []
            if lane.get("stage"):
                extra.append(f"stage={lane['stage']}")
            if lane.get("state") and lane["state"] not in ("PENDING", "MET"):
                extra.append(f"health={lane['state']}")
            if lane.get("quiet_minutes") is not None and not kr["state"].startswith(("yes", "closed", "是", "结案")):
                extra.append(f"quiet={lane['quiet_minutes']}m")
            suffix = f" ({', '.join(extra)})" if extra else ""
            lines.append(f"  - {kr['id']} [{kr['state']}]: {kr['value']} / {kr['target']} — {kr['title']}{suffix}")

    if summary["guards"]:
        lines.append("")
        lines.append("Guards:")
        for g in summary["guards"]:
            gid = g.get("guard") or g.get("id")
            gstate = g.get("state")
            lines.append(f"  - {gid} [{gstate}]: {g.get('value')} / {g.get('target') or 'exit 0'} — {g.get('title')}")

    if summary["alerts"]:
        lines.append("")
        lines.append(f"Alerts ({len(summary['alerts'])}):")
        for a in summary["alerts"]:
            h = a.get("handoff") or {}
            lines.append(
                f"  ! {a['reason']} {a['kr']} (owner={a['owner']}, handoff={h.get('state', '-')}/{h.get('by', '-')}): "
                f"{str(a.get('detail', ''))[:120]}"
            )

    lines.append("")
    lines.append("Roles:")
    for role, info in sessions.items():
        if info.get("retired"):
            continue
        live_tag = "LIVE" if info.get("live") else "DEAD"
        quiet = "?" if info.get("quiet_minutes") is None else f"{info['quiet_minutes']}m"
        lines.append(f"  - {role:<20} {live_tag:<4} state={info.get('state'):<10} quiet={quiet}")

    if active_orders or open_events:
        lines.append("")
        lines.append(f"Work Orders ({len(active_orders)} active, {len(open_events)} open events):")
        for o in active_orders:
            rev = f" r{o['amended_revision']}" if o.get("amended_revision") else ""
            lines.append(f"  - {o['id']} [{o['state']}{rev}]: {str(o.get('goal', ''))[:100]}")
            for r in (o.get("receipts") or [])[:6]:
                tid = f" ({r['task_id']})" if r.get("task_id") else ""
                lines.append(f"      * {r.get('lane')}: {r.get('stage')}{tid} [{_fmt_age(r.get('at'))}] {str(r.get('note', ''))[:80]}")
        for e in open_events[:5]:
            lines.append(f"  * event {e['key']} [{e['kind']}]: {str(e.get('summary', ''))[:100]}")

    lines.append("")
    lines.append(
        f"Governance: rules v{gov.get('rules_version', 0)}"
        f" | open_proposals={', '.join(gov.get('open_proposals') or ()) or 'none'}"
        f" | stale_active_acks={', '.join(gov.get('stale_active_roles') or ()) or 'none'}"
    )
    if advice_head:
        lines.append(f"Latest Advice: {advice_head}")

    return summary, lines
