"""Provenance of rsearch-generated settings and brief files. Never infer ownership from a filename."""
import json
import os
import re
import shlex
import stat

from rsearch_io import sha256_bytes as digest
from rsearch_lib import SKILL

BIN = os.path.join(SKILL, "bin")
POLICY_VERSION = 1


def settings_bytes(settings):
    return (json.dumps(settings, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode()


def primary_guard_prefix(ctx):
    """Prefix the PreToolUse hook; a guard refusal (exit 2) never falls through to allow."""
    return shlex.join([ctx.python, "-I", "-B", os.path.join(BIN, "rsearch_primary.py"), ctx.root]) + " || exit 2; "


def legacy_generated(ctx, key, data, wanted):
    """Recognize unrecorded pre-v1 generated settings only when all bytes match a known earlier rendering."""
    if key != "settings":
        return False
    try:
        old, known = json.loads(data), json.loads(wanted)
        for name in ("SessionStart", "Stop"):
            groups = list(known["hooks"].get(name, []))
            old_groups = old["hooks"].get(name, [])
            if len(old_groups) < len(groups):
                if not any(h.get("asyncRewake") for g in old_groups for h in g.get("hooks", [])):
                    groups = [g for g in groups if not any(h.get("asyncRewake") for h in g["hooks"])]
                if not any("rule-check" in str(h.get("command", "")) for g in old_groups for h in g.get("hooks", [])):
                    groups = [g for g in groups if not any("rule-check" in str(h.get("command", "")) for h in g["hooks"])]
                if groups:
                    known["hooks"][name] = groups
                else:
                    known["hooks"].pop(name, None)
        if known["env"].get("RSEARCH_ROLE") == "worker":
            pre = known["hooks"]["PreToolUse"][0]["hooks"][0]
            older = old["hooks"]["PreToolUse"][0]["hooks"][0].get("command")
            prefix = primary_guard_prefix(ctx)
            if pre["command"].startswith(prefix) and older == pre["command"][len(prefix):]:
                pre["command"] = older
        old_deny = set(old.get("permissions", {}).get("deny", ()))
        extra_protections = [d for d in known["permissions"]["deny"] if d not in old_deny and (
            d.startswith("Write(") or "/.rsearch/okr/**" in d or "/.rsearch/rules/**" in d
            or "/.rsearch/proposals/**" in d or "FLOWER.md" in d)]
        if extra_protections:
            known["permissions"]["deny"] = [d for d in known["permissions"]["deny"] if d not in extra_protections]
        if old.get("hooks", {}).get("PostToolUse") and known.get("hooks", {}).get("PostToolUse"):
            old_post = old["hooks"]["PostToolUse"][0]["hooks"][0].get("command")
            post = known["hooks"]["PostToolUse"][0]["hooks"][0]
            prefix = "[ ! -s %s ] && " % shlex.quote(os.path.join(ctx.runtime, "work.pending"))
            if post["command"].startswith(prefix) and old_post == post["command"][len(prefix):]:
                post["command"] = old_post
        if "PostToolUse" not in old["hooks"]:
            known["hooks"].pop("PostToolUse")
            if "AskUserQuestion" not in old["permissions"]["deny"]:
                known["permissions"]["deny"].remove("AskUserQuestion")
                return data == settings_bytes(known)
        if "workflowSizeGuideline" in known:
            size, limit = old["workflowSizeGuideline"], old["env"]["CLAUDE_CODE_WORKFLOW_MAX_CONCURRENT_AGENTS"]
            if (size not in ("small", "medium", "large", "unrestricted") or not isinstance(limit, str)
                    or not re.fullmatch(r"[1-9][0-9]{0,2}|1000", limit)):
                return False
            known["workflowSizeGuideline"] = size
            known["env"]["CLAUDE_CODE_WORKFLOW_MAX_CONCURRENT_AGENTS"] = limit
        return data == settings_bytes(known)
    except (KeyError, IndexError, TypeError, ValueError, RecursionError):
        return False


def policy_read(path):
    """Read a regular non-linked policy file up to 1 MiB, or return None if absent."""
    if os.path.realpath(path) != path:
        raise OSError("generated path contains a symbolic link")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 1 << 20:
        raise OSError("not a single regular generated file of at most 1 MiB")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as f:
        actual = os.fstat(f.fileno())
        if not os.path.samestat(st, actual) or actual.st_nlink != 1:
            raise OSError("file changed during inspection")
        data = f.read((1 << 20) + 1)
    if len(data) > 1 << 20:
        raise OSError("file exceeds the generated file limit")
    return data
