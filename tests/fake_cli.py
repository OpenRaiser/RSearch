#!/usr/bin/env python3.12
"""fake_cli.py - a stand-in for `claude` in the tests of rsearch-run.

It keeps session rows and call records in the JSON file named by FAKE_NATIVE_STATE.
No model, no network, no real process. Commands:

  agents --json --all [--cwd ROOT]
  --bg --session-id|--resume UUID --name NAME --model M --effort E \
       --permission-mode MODE --settings FILE [--fallback-model F] PROMPT
  stop ID | respawn ID | attach ID | logs ID

Error switches (all optional):
  FAKE_NATIVE_LIST_ERROR=1       list exits 1
  FAKE_NATIVE_LIST_MALFORMED=1   list prints broken JSON
  FAKE_NATIVE_LIST_EMPTY=1       list prints nothing
  FAKE_NATIVE_LIST_SHAPE=object  list prints {"agents": [...]} instead of an array
  FAKE_NATIVE_IGNORE_CWD=1       list ignores --cwd
  FAKE_NATIVE_IGNORE_SESSION_ID=1  --bg uses a different UUID
  FAKE_NATIVE_BG_ERROR=1         --bg exits 1
  FAKE_NATIVE_RESUME_ERROR=1     --resume exits 1
  FAKE_NATIVE_STOP_ERROR=1       stop exits 1
"""
import fcntl, json, os, re, sys, time, uuid
from contextlib import contextmanager

STATE = os.environ.get("FAKE_NATIVE_STATE")
ARGV = sys.argv[1:]


def die(message, code=1):
    sys.stderr.write("fake-native-cli: %s\n" % message)
    sys.exit(code)


if not STATE:
    die("FAKE_NATIVE_STATE is not set", 2)


def load():
    try:
        with open(STATE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except ValueError:
        die("state file is not JSON", 2)
    data.setdefault("sessions", [])
    data.setdefault("calls", [])
    data.setdefault("counters", {})
    data.setdefault("next_id", 1)
    return data


def save(data):
    tmp = "%s.%d.tmp" % (STATE, os.getpid())
    os.makedirs(os.path.dirname(STATE) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


@contextmanager
def locked():
    os.makedirs(os.path.dirname(STATE) or ".", exist_ok=True)
    with open(STATE + ".lock", "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def value(flag):
    return ARGV[ARGV.index(flag) + 1] if flag in ARGV and ARGV.index(flag) + 1 < len(ARGV) else None


def settings_summary(path):
    try:
        with open(path, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        return {"readable": False}
    permissions = s.get("permissions") if isinstance(s, dict) else None
    text = json.dumps(s, ensure_ascii=False) if isinstance(s, dict) else ""
    return {"readable": isinstance(s, dict),
            "permissions": permissions,
            "worktree": s.get("worktree") if isinstance(s, dict) else None,
            "has_crossSessionInbound": "crossSessionInbound" in s if isinstance(s, dict) else False,
            "has_trust_key": any("trust" in str(k).lower() for k in s) if isinstance(s, dict) else False,
            "has_defaultMode": isinstance(permissions, dict) and "defaultMode" in permissions,
            "mentions_bypassPermissions": "bypassPermissions" in text}


def env_summary():
    names = sorted(k for k in os.environ
                   if re.match(r"^(CLAUDE|RSEARCH|CROSS|ANTHROPIC)", k)
                   and not re.search(r"TOKEN|KEY|SECRET", k, re.I))
    safe = {k: os.environ.get(k) for k in ("RSEARCH_ROLE", "RSEARCH_RUN", "RSEARCH_HOME", "RSEARCH_DIR",
                                           "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR")}
    return {"names": names, "values": safe}


def record(data, command, extra=None):
    item = {"command": command, "argv": list(ARGV), "cwd": os.path.realpath(os.getcwd()),
            "has_p": "-p" in ARGV or "--print" in ARGV, "env": env_summary()}
    if extra:
        item.update(extra)
    data["calls"].append(item)
    data["counters"][command] = int(data["counters"].get(command) or 0) + 1
    return item


def find(data, ident):
    for row in data["sessions"]:
        if str(row.get("id")) == str(ident) or str(row.get("sessionId")) == str(ident):
            return row
    return None


def make_row(data, sid, name):
    row = {"id": str(data["next_id"]), "kind": "background", "state": "working",
           "sessionId": sid, "name": name or "", "cwd": os.path.realpath(os.getcwd()),
           "pid": os.getpid(), "startedAt": time.time_ns(), "status": "busy"}
    data["next_id"] = int(data["next_id"]) + 1
    data["sessions"].append(row)
    return row


def command_agents(data):
    record(data, "agents")
    if os.environ.get("FAKE_NATIVE_LIST_ERROR"):
        save(data)
        die("native list failed", 1)
    if os.environ.get("FAKE_NATIVE_LIST_EMPTY"):
        save(data)
        return
    if os.environ.get("FAKE_NATIVE_LIST_MALFORMED"):
        save(data)
        print("{not json")
        return
    cwd = value("--cwd")
    rows = data["sessions"]
    if cwd and not os.environ.get("FAKE_NATIVE_IGNORE_CWD"):
        cwd = os.path.realpath(cwd)
        rows = [r for r in rows if os.path.realpath(str(r.get("cwd") or "")) == cwd]
    save(data)
    if os.environ.get("FAKE_NATIVE_LIST_SHAPE") == "object":
        print(json.dumps({"agents": rows}, ensure_ascii=False))
    else:
        print(json.dumps(rows, ensure_ascii=False))


def command_stop(data, ident):
    paused = None
    root = os.environ.get("FAKE_NATIVE_ROOT")
    if root:
        paused = os.path.exists(os.path.join(root, ".rsearch", "runtime", "PAUSED"))
    record(data, "stop", {"id": str(ident), "paused_present": paused})
    if os.environ.get("FAKE_NATIVE_STOP_ERROR"):
        save(data)
        die("stop failed", 1)
    row = find(data, ident)
    if row is None:
        save(data)
        die("no such native session: %s" % ident, 1)
    row["state"], row["status"], row["waitingFor"], row["pid"] = "stopped", None, None, None
    save(data)
    print(json.dumps(row, ensure_ascii=False))


def command_bg(data):
    resume = value("--resume")
    requested = value("--session-id") or resume
    name = value("--name") or ""
    settings_path = value("--settings")
    extra = {"resume": bool(resume), "requested_session_id": requested, "name": name,
             "model": value("--model"), "effort": value("--effort"),
             "permission_mode": value("--permission-mode"),
             "settings": settings_summary(settings_path) if settings_path else {"readable": False},
             "fallback_model": value("--fallback-model"), "prompt": (ARGV[-1] if ARGV else "")[:120]}
    item = record(data, "resume" if resume else "bg", extra)
    if item["has_p"]:
        save(data)
        die("-p is not a native background launch", 2)
    if resume:
        if os.environ.get("FAKE_NATIVE_RESUME_ERROR"):
            save(data)
            die("resume failed", 1)
        row = find(data, resume)
        if row is not None and row.get("pid"):
            save(data)
            die("refusing to resume a live session", 7)
        if os.environ.get('FAKE_NATIVE_IGNORE_SESSION_ID'):
            row = make_row(data, str(uuid.uuid4()), name)
        elif row is None:
            row = make_row(data, resume, name)
        row.update(state='working', status='busy', waitingFor=None, pid=os.getpid(), startedAt=time.time_ns())
        row['name'] = name or row.get('name') or ''
        item['actual_session_id'] = row['sessionId']
    else:
        if os.environ.get("FAKE_NATIVE_TRUST_ERROR"):
            save(data)
            die("Workspace not trusted: accept the trust dialog first", 1)
        if os.environ.get("FAKE_NATIVE_BG_ERROR"):
            save(data)
            die("background launch failed", 1)
        sid = requested
        if os.environ.get("FAKE_NATIVE_IGNORE_SESSION_ID"):
            sid = str(uuid.uuid4())
        row = make_row(data, sid, name)
        item["actual_session_id"] = sid
    save(data)
    print(json.dumps(row, ensure_ascii=False))


def command_simple(data, command, ident):
    record(data, command, {"id": str(ident)})
    row = find(data, ident)
    if row is None:
        save(data)
        die("no such native session: %s" % ident, 1)
    if command == "respawn":
        row["state"], row["status"] = "working", "busy"
    save(data)
    print(json.dumps(row, ensure_ascii=False))


def main():
    with locked():
        data = load()
        argv = ARGV[1:] if ARGV[:1] == ["--"] else ARGV
        if ARGV[:1] == ["--bg"]:
            command_bg(data)
            return
        sub = argv[0] if argv else ""
        rest = argv[1:]
        if sub == "agents":
            command_agents(data)
        elif sub == "stop" and rest:
            command_stop(data, rest[0])
        elif sub in ("respawn", "attach", "logs") and rest:
            command_simple(data, sub, rest[0])
        else:
            save(data)
            die("unknown invocation: %s" % " ".join(ARGV), 2)


if __name__ == "__main__":
    main()
