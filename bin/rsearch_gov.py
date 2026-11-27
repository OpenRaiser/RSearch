"""rsearch_gov: legislative proposals, versioned rules, hot-reload acks, and flower guard.

Separation of powers:
  Main Agent  applies/rejects proposals, publishes versioned .rsearch/rules/*.md
  Worker      reads .rsearch/rules/worker.md (main + sub-workers), acks updates
  Advisor     reads .rsearch/rules/advisor.md, acks updates
  Flower      reads .rsearch/rules/flower.md, proposes/verifies rules, never mutates project/jobs
"""
import argparse, json, os, re, shlex, shutil, sys, tempfile
from contextlib import ExitStack

from rsearch_io import (
    RecordError as GovError, local_path as _local_path, now_tz as now,
    read_json, record_lock as _locked, sha256_text, write_text,
)
from rsearch_lib import SKILL, control_dir, document, run_id

RULE_TARGETS = ("worker", "advisor", "flower")
PROPOSAL_TARGETS = ("worker", "advisor", "flower", "both")
PROPOSAL_ID = re.compile(r"P-[0-9]{3,}")
TEMPLATE_RULES = os.path.join(SKILL, "template", "rules")

# Read-only / scheduling tools always allowed for Flower.
FLOWER_PASS_TOOLS = frozenset({"Read", "Glob", "Grep", "ToolSearch", "CronCreate", "CronList", "CronDelete"})
# Only literal argv and read-only pipelines/conditionals are recognized, not general Bash.
# Preserve quoting: an arrow in an evidence string is data, not an output redirection.
_QUERY_TOKEN = re.compile(r'''[ \t]+|(?P<join>&&|\|)|(?P<word>(?:[\w@%+=:,./-]|'[^']*'|"[^"$`\\!]*")+)''')
_QUERY_READERS = frozenset({"cat", "head", "tail", "wc", "grep", "ls", "stat", "ps", "uptime"})
_H2_RE = re.compile(r"^##\s+\S", re.M)
_PATH_LIKE_RE = re.compile(r"^(?:~?/|(?:\.\.?/)+)[^\s]+\.(?:md|txt|markdown)$", re.I)


def rules_dir(root):
    return os.path.join(control_dir(root), "rules")


def proposals_dir(root):
    return os.path.join(control_dir(root), "proposals")


def rule_path(root, target):
    if target not in RULE_TARGETS:
        raise GovError("unknown rule target %r (expected one of %s)" % (target, ", ".join(RULE_TARGETS)))
    return os.path.join(rules_dir(root), f"{target}.md")


def version_path(root):
    return os.path.join(rules_dir(root), "version.json")


def ack_path(root, role):
    if not rule_target_for_role(role):
        raise GovError("invalid governance role %r" % role)
    return _local_path(os.path.join(control_dir(root), "runtime", "rule-ack", f"{role}.json"), file=True)


def main_session_path(root):
    return _local_path(os.path.join(control_dir(root), "runtime", "main.json"), file=True)


def rule_target_for_role(role):
    if not isinstance(role, str):
        return None
    if role == "worker" or re.fullmatch(r"worker-[a-z][a-z0-9-]{0,31}", role):
        return "worker"
    return role if role in ("advisor", "flower") else None


def _install_records(changes):
    """Stage every destination under the caller's locks; roll back a failed replacement."""
    with ExitStack() as stack:
        dirs, staged, replaced = {}, [], []
        for path, text in changes.items():
            _local_path(path, file=True)
            parent, name = os.path.split(path)
            if parent not in dirs:
                dirs[parent] = stack.enter_context(tempfile.TemporaryDirectory(dir=parent, prefix=".publish-"))
            new = os.path.join(dirs[parent], name)
            old = new + ".old" if os.path.exists(path) else None
            if old:
                shutil.copy2(path, old)
            write_text(new, text, sync=True)
            staged.append((path, new, old))
        try:
            for path, new, old in staged:
                os.replace(new, path)
                replaced.append((path, old))
        except OSError:
            for path, old in reversed(replaced):
                if old is None:
                    os.unlink(path)
                else:
                    os.replace(old, path)
            raise


def _require_main():
    if os.environ.get("RSEARCH_ROLE") or os.environ.get("RSEARCH_RUN"):
        raise GovError("only Main Agent can publish, initialize or reject rules")


def _require_project(root):
    """A managed role may inspect other runs, but writes belong to its own run."""
    if os.environ.get("RSEARCH_ROLE") or os.environ.get("RSEARCH_RUN"):
        bound = os.environ.get("RSEARCH_DIR")
        if (not os.environ.get("RSEARCH_ROLE") or not bound or os.path.realpath(bound) != os.path.realpath(root)
                or os.environ.get("RSEARCH_RUN") != run_id(root)):
            raise GovError("managed governance writes must target the session's own project and run")


# ------------------------------------------------------------------------------------------------- main session

def save_main_session(root, session_name, caller_id=None):
    name = " ".join(str(session_name or "").split()) or None
    previous = read_json(main_session_path(root), {})
    if not name:
        if session_name is not None:
            raise GovError("main session name cannot be blank")
        # A new, unaddressable window still takes over; never send its proposals to the old one.
        # A shell-only resume (no window identity) keeps the explicit route.
        if not caller_id or not previous.get('session_name') or caller_id == previous.get('caller_id'):
            return previous
    if name == previous.get('session_name') and (not caller_id or caller_id == previous.get('caller_id')):
        return previous
    data = {"session_name": name, "caller_id": caller_id, "updated_at": now()}
    write_text(main_session_path(root), json.dumps(data, ensure_ascii=False, indent=1) + "\n", sync=True)
    return data


def read_main_session(root):
    data = read_json(main_session_path(root), {})
    name = data.get("session_name") if isinstance(data, dict) else None
    return name if isinstance(name, str) and name.strip() else None


# ------------------------------------------------------------------------------------------------- rules & acks

def read_rule_version(root):
    data = read_json(version_path(root), None)
    return data if isinstance(data, dict) and isinstance(data.get("version"), int) else None


def init_rules(root, force=False):
    """Initialize .rsearch/rules/{worker,advisor,flower}.md and version.json idempotently."""
    _require_main()
    rdir = rules_dir(root)
    with _locked(rdir):
        os.makedirs(_local_path(os.path.join(proposals_dir(root), "drafts")), exist_ok=True)
        vpath = _local_path(version_path(root), file=True)
        existing = read_rule_version(root)
        if os.path.exists(vpath) and existing is None:
            raise GovError("cannot initialize over an invalid rule version; restore version.json first")
        changes, created = {}, []
        for target in RULE_TARGETS:
            dst = _local_path(rule_path(root, target), file=True)
            if force or not os.path.isfile(dst):
                src = os.path.join(TEMPLATE_RULES, f"{target}.md")
                body = _read_input(src)
                if not body.strip():
                    raise GovError("missing rule template %s" % src)
                if existing and not force and (existing.get("sha256") or {}).get(target) != sha256_text(body):
                    raise GovError("missing published rule %s; restore it or explicitly reset the rules" % dst)
                changes[dst] = body
                created.append(target)
        version = existing["version"] if existing else 0
        changelog = _local_path(os.path.join(rdir, "changelog.md"), file=True)
        if existing is None or force:
            version += 1
            summary = "reset rules to templates" if existing else "initial rules"
            history = _read_record(changelog).rstrip() if os.path.exists(changelog) else "# Rules Changelog\n"
            changes[changelog] = history + f"\n- v{version} ({now()}): {summary}\n"
            hashes = {}
            for target in RULE_TARGETS:
                path = rule_path(root, target)
                hashes[target] = sha256_text(changes[path] if path in changes else _read_record(path))
            ver = dict(version=version, updated_at=now(), targets=list(RULE_TARGETS),
                       target_versions={t: version for t in RULE_TARGETS}, proposal_id=None, summary=summary, sha256=hashes)
            changes[vpath] = json.dumps(ver, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        elif not os.path.exists(changelog):
            raise GovError("missing published rules changelog; restore it before publishing another revision")
        _install_records(changes)
        return {"version": version, "created": created, "rules_dir": rdir}


def record_ack(root, role, *, target_ver=None, sha=None):
    _require_project(root)
    target = rule_target_for_role(role)
    if not target:
        raise GovError("role %r has no rule target" % role)
    ver = read_rule_version(root)
    if ver is None:
        raise GovError("no .rsearch/rules/version.json found; run rsearch-gov init-rules first")
    tver = target_ver if target_ver is not None else int((ver.get("target_versions") or {}).get(target, ver["version"]))
    digest = sha if sha is not None else (ver.get("sha256") or {}).get(target, "")
    rec = {"role": role, "target": target, "seen_version": ver["version"], "target_version": tver,
           "sha256": digest, "ack_at": now()}
    write_text(ack_path(root, role), json.dumps(rec, ensure_ascii=False, indent=1) + "\n", sync=True)
    return rec


def ack_command(root):
    return shlex.join([os.path.join(SKILL, 'bin', 'rsearch-gov'), 'ack', os.path.realpath(root)])


def pending_rule_notice(root, role):
    """Return a concise hot-reload notice when this role's rule file changed since its last ack, else None."""
    target = rule_target_for_role(role)
    if not target:
        return None
    ver = read_rule_version(root)
    if not ver:
        return None
    current_sha = (ver.get("sha256") or {}).get(target)
    if not current_sha:
        return None
    tver = int((ver.get("target_versions") or {}).get(target, 1))
    ack = read_json(ack_path(root, role), None)
    if isinstance(ack, dict):
        if ack.get("sha256") == current_sha:
            return None
    elif tver <= 1:
        return None  # v1 is loaded at SessionStart; avoid spurious Stop block before any rule amendment
    latest = target in (ver.get('targets') or ())
    pid = f" ({ver['proposal_id']})" if latest and ver.get('proposal_id') else ''
    summary = ver.get('summary') if latest else 'rules updated'
    path = rule_path(root, target)
    return (f"rsearch-gov: rules/{target}.md updated to v{tver}{pid}: {summary}\n"
            f"Read {path} now, follow the updated rules, then run: {ack_command(root)}")


# --------------------------------------------------------------------------------------------------- proposals

def _split_frontmatter(text):
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text
    meta = {}
    for line in text[4:end].splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip()
    return meta, text[end + 5:]


def _format_proposal(meta, body):
    order = ("id", "status", "created_at", "author", "target", "title",
             "applied_version", "applied_at", "rejected_at", "reason", "verified_at", "verdict")
    keys = [k for k in order if k in meta] + [k for k in meta if k not in order]
    head = "\n".join(f"{k}: {meta[k]}" for k in keys)
    return f"---\n{head}\n---\n\n{body.lstrip()}"


def proposal_path(root, pid):
    if not PROPOSAL_ID.fullmatch(str(pid or "")):
        raise GovError("invalid proposal id %r (expected P-001)" % pid)
    return _local_path(os.path.join(proposals_dir(root), f"{pid}.md"), file=True)


def _read_proposal(root, pid):
    path = proposal_path(root, pid)
    if not os.path.isfile(path):
        raise GovError("proposal %s does not exist" % pid)
    meta, body = _split_frontmatter(_read_record(path))
    if meta.get("id") != pid or meta.get("target") not in PROPOSAL_TARGETS:
        raise GovError("invalid proposal metadata in %s" % path)
    return path, meta, body


def _read_record(path):
    # Read entire records for read/modify/write: read_text() is a bounded display snapshot.
    with open(_local_path(path, file=True), encoding="utf-8", newline="") as f:
        return f.read()


def _read_input(path):
    if not os.path.isfile(path):
        raise GovError("--file requires a regular file: %s" % path)
    limit = 4 << 20
    with open(path, "rb") as f:
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise GovError("--file input exceeds 4 MiB; no changes made")
    return raw.decode("utf-8")


def propose(root, target, title, body, author=None):
    _require_project(root)
    role = os.environ.get("RSEARCH_ROLE", "")
    if role and role != "flower":
        raise GovError("only flower or Main Agent can submit rule proposals (not %s)" % role)
    if target not in PROPOSAL_TARGETS:
        raise GovError("proposal target must be one of %s" % ", ".join(PROPOSAL_TARGETS))
    title = " ".join(str(title or "").split())
    if not title or not str(body or "").strip():
        raise GovError("proposal requires non-empty --title and body")
    pdir = proposals_dir(root)
    with _locked(pdir):
        nums = [int(name[2:-3]) for name in os.listdir(pdir) if name.endswith(".md") and PROPOSAL_ID.fullmatch(name[:-3])]
        pid = f"P-{(max(nums, default=0) + 1):03d}"
        meta = {
            "id": pid,
            "status": "open",
            "created_at": now(),
            "author": author or role or "main",
            "target": target,
            "title": title,
        }
        path = os.path.join(pdir, f"{pid}.md")
        write_text(path, _format_proposal(meta, body.rstrip() + "\n"), sync=True)
    return {"id": pid, "path": path, "meta": meta, "main_session": read_main_session(root)}


def list_proposals(root, status="all"):
    pdir = proposals_dir(root)
    if not os.path.isdir(pdir):
        return []
    items = []
    for name in sorted(os.listdir(pdir)):
        if not name.endswith(".md") or not PROPOSAL_ID.fullmatch(name[:-3]):
            continue
        pid = name[:-3]
        path = os.path.join(pdir, name)
        try:
            _, meta, _ = _read_proposal(root, pid)
        except (ValueError, OSError) as exc:
            # Never send Main to another proposal using an ID copied into this header.
            meta = {"id": pid, "status": "invalid", "reason": str(exc)}
        meta["path"] = path
        if status == "all" or meta.get("status") == status:
            items.append(meta)
    return items


def _active_sessions_for_target(root, target):
    manifest = read_json(os.path.join(control_dir(root), "runtime", "sessions.json"), {})
    roles = manifest.get("roles") if isinstance(manifest, dict) else None
    if not isinstance(roles, dict):
        return []
    out = []
    for role, rec in roles.items():
        if not isinstance(rec, dict) or rec.get("retired"):
            continue
        if rule_target_for_role(role) == target and rec.get("name"):
            out.append(rec["name"])
    return sorted(out)


def _looks_like_file_path(text):
    """Detect accidental file paths passed to --append instead of --append-file."""
    stripped = text.strip()
    if not stripped or "\n" in stripped or len(stripped) > 512:
        return False
    if _PATH_LIKE_RE.match(stripped):
        return True
    expanded = os.path.expanduser(stripped)
    return (stripped.startswith(("/", "./", "../", "~/")) or os.sep in stripped) and os.path.isfile(expanded)


def _check_replace_safety(old_text, new_text, target):
    """Guard against accidentally wiping a full rule file with a single-section draft."""
    old_s, new_s = old_text.strip(), new_text.strip()
    if not old_s:
        return
    old_h2 = len(_H2_RE.findall(old_s))
    new_h2 = len(_H2_RE.findall(new_s))
    shrank = len(old_s) >= 400 and len(new_s) < len(old_s) * 0.5
    lost_sections = old_h2 >= 2 and new_h2 < (old_h2 + 1) // 2
    if shrank or lost_sections:
        raise GovError(
            f"refusing to overwrite rules/{target}.md ({len(old_s.splitlines())} lines, {old_h2} sections) "
            f"with a much smaller file ({len(new_s.splitlines())} lines, {new_h2} sections). "
            "Use --append-file to append a section, or pass --replace to confirm full-file replacement."
        )


def apply_rule(root, target, *, content=None, append=None, summary="", proposal_id=None, replace=False):
    _require_main()
    if target not in RULE_TARGETS:
        raise GovError("apply target must be one of %s" % ", ".join(RULE_TARGETS))
    if (content is None) == (append is None):
        raise GovError("specify exactly one of --file, --append, or --append-file")
    if not (content if content is not None else append).strip():
        raise GovError("the proposed rule text cannot be empty")
    summary = " ".join(str(summary or "").split())
    if not summary:
        raise GovError("apply requires a concise --summary")
    # All decision writers acquire the proposal lock first. Do not publish anything
    # on behalf of a missing, stale, or incorrectly targeted proposal.
    with _locked(proposals_dir(root)):
        if proposal_id is not None:
            ppath, meta, body = _read_proposal(root, proposal_id)
            required = {"worker", "advisor"} if meta["target"] == "both" else {meta["target"]}
            applied = meta.get("applied_targets", "").split(",") if meta.get("applied_targets") else []
            if meta.get("status") != "open" or target not in required or target in applied:
                raise GovError("proposal %s is not open for target %s" % (proposal_id, target))
        init_rules(root)
        rdir = rules_dir(root)
        with _locked(rdir):
            dst = rule_path(root, target)
            old_text = _read_record(dst)
            if content is not None:
                if not replace:
                    _check_replace_safety(old_text, content, target)
                new_text = content if content.endswith("\n") else content + "\n"
                mode = "replace"
            else:
                new_text = old_text.rstrip() + "\n\n" + append.strip() + "\n"
                mode = "append"
            ver = read_rule_version(root)
            if ver is None:
                raise GovError("missing rule version; no revision published")
            next_ver = ver["version"] + 1
            tvers = dict(ver.get("target_versions") or {t: 1 for t in RULE_TARGETS})
            tvers[target] = next_ver
            hashes = {t: sha256_text(new_text if t == target else _read_record(rule_path(root, t))) for t in RULE_TARGETS}
            new_ver = dict(version=next_ver, updated_at=now(), targets=[target], target_versions=tvers,
                           proposal_id=proposal_id, summary=summary, sha256=hashes)
            changelog = os.path.join(rdir, "changelog.md")
            pid_note = f" [{proposal_id}]" if proposal_id else ""
            log = _read_record(changelog).rstrip() + f"\n- v{next_ver} ({now()}) `{target}`{pid_note}: {summary}\n"
            if proposal_id is not None:
                applied.append(target)
                meta["applied_targets"] = ",".join(applied)
                meta["status"] = "applied" if set(applied) == required else "open"
                prev = meta.get("applied_version")
                meta["applied_version"] = f"{prev},v{next_ver}" if prev else f"v{next_ver}"
                meta["applied_at"] = now()
            changes = {dst: new_text, changelog: log}
            if proposal_id is not None:
                changes[ppath] = _format_proposal(meta, body)
            # Publish the version marker only after the rule and its decision records exist.
            changes[version_path(root)] = json.dumps(new_ver, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
            _install_records(changes)
    return {
        "version": next_ver,
        "target": target,
        "mode": mode,
        "before_lines": len(old_text.splitlines()),
        "after_lines": len(new_text.splitlines()),
        "rule_path": rule_path(root, target),
        "proposal_id": proposal_id,
        "summary": summary,
        "notify_sessions": _active_sessions_for_target(root, target),
        "flower_session": next(iter(_active_sessions_for_target(root, "flower")), None),
    }


def reject_proposal(root, pid, reason):
    _require_main()
    reason = " ".join(str(reason or "").split())
    if not reason:
        raise GovError("reject requires --reason")
    with _locked(proposals_dir(root)):
        ppath, meta, body = _read_proposal(root, pid)
        if meta.get("status") != "open" or meta.get("applied_version"):
            raise GovError("only an open, unpublished proposal can be rejected: %s" % pid)
        meta["status"] = "rejected"
        meta["rejected_at"] = now()
        meta["reason"] = reason
        body = body.rstrip() + f"\n\n## Main Agent Decision ({now()})\n- Verdict: rejected\n- Reason: {reason}\n"
        write_text(ppath, _format_proposal(meta, body), sync=True)
    return {"id": pid, "status": "rejected", "reason": reason,
            "flower_session": next(iter(_active_sessions_for_target(root, "flower")), None)}


def verify_proposal(root, pid, verdict, evidence):
    _require_project(root)
    role = os.environ.get("RSEARCH_ROLE", "")
    if role and role != "flower":
        raise GovError("only flower or Main Agent can verify proposal outcomes (not %s)" % role)
    if verdict not in ("effective", "ineffective"):
        raise GovError("verdict must be effective or ineffective")
    evidence = " ".join(str(evidence or "").split())
    if not evidence:
        raise GovError("verify requires --evidence")
    with _locked(proposals_dir(root)):
        ppath, meta, body = _read_proposal(root, pid)
        if meta.get("status") not in ("applied", "verified") or not meta.get("applied_version"):
            raise GovError("proposal %s is %s; only applied proposals can be verified" % (pid, meta.get("status")))
        meta["status"] = "verified"
        meta["verified_at"] = now()
        meta["verdict"] = verdict
        body = body.rstrip() + f"\n\n## Verification Record ({now()})\n- Verdict: {verdict}\n- Evidence: {evidence}\n"
        with _locked(rules_dir(root)):
            changelog = os.path.join(rules_dir(root), "changelog.md")
            log = _read_record(changelog).rstrip() + f"\n- verify [{pid}] ({now()}): {verdict} — {evidence}\n"
            _install_records({changelog: log, ppath: _format_proposal(meta, body)})
    return {"id": pid, "status": "verified", "verdict": verdict, "evidence": evidence,
            "main_session": read_main_session(root)}


def _is_active_role(roles_manifest, role):
    """Active roles exclude retired sub-workers and finished dead sub-workers."""
    if role in RULE_TARGETS:
        return True
    rec = roles_manifest.get(role) if isinstance(roles_manifest, dict) else None
    if not isinstance(rec, dict) or rec.get("retired"):
        return False
    return rec.get("state") not in ("done", "completed", "stopped", "exited")


def gov_status(root):
    ver = read_rule_version(root)
    manifest = read_json(os.path.join(control_dir(root), "runtime", "sessions.json"), {})
    roles_manifest = manifest.get("roles") if isinstance(manifest, dict) else {}
    acks, active_acks = {}, {}
    ack_dir = os.path.join(control_dir(root), "runtime", "rule-ack")
    if os.path.isdir(ack_dir):
        for name in sorted(os.listdir(ack_dir)):
            if name.endswith(".json"):
                rec = read_json(os.path.join(ack_dir, name), {})
                if isinstance(rec, dict):
                    role = name[:-5]
                    target = rule_target_for_role(role)
                    cur_sha = (ver.get("sha256") or {}).get(target) if ver and target else None
                    entry = {
                        "seen_version": rec.get("seen_version"),
                        "up_to_date": bool(cur_sha and rec.get("sha256") == cur_sha),
                        "ack_at": rec.get("ack_at"),
                    }
                    acks[role] = entry
                    if _is_active_role(roles_manifest, role):
                        active_acks[role] = entry
    all_props = list_proposals(root, "all")
    stale_active = [r for r, info in active_acks.items() if not info["up_to_date"]]
    return {
        "rules_version": ver["version"] if ver else 0,
        "updated_at": ver.get("updated_at") if ver else None,
        "summary": ver.get("summary") if ver else None,
        "proposal_id": ver.get("proposal_id") if ver else None,
        "open_proposals": [p["id"] for p in all_props if p.get("status") == "open"],
        "total_proposals": len(all_props),
        "main_session": read_main_session(root),
        "acks": acks,
        "active_acks": active_acks,
        "stale_active_roles": stale_active,
    }


# ------------------------------------------------------------------------------------------------ flower guard

def _resolve_in_project(root, raw_path, cwd):
    if not isinstance(raw_path, str) or not raw_path.strip() or "\0" in raw_path:
        raise GovError("missing file_path")
    base = cwd if isinstance(cwd, str) and os.path.isabs(cwd) else root
    joined = raw_path if os.path.isabs(raw_path) else os.path.join(base, raw_path)
    return os.path.abspath(_local_path(joined, file=True))


def _query_argv(root, cwd, argv):
    if not argv or not argv[0]:
        return False
    exe, *args = argv
    name = os.path.basename(exe)
    # Resolve explicitly named scripts relative to the tool's actual cwd, not the hook's cwd.
    found = (os.path.join(cwd, exe) if "/" in exe else shutil.which(exe))
    resolved = os.path.realpath(found) if found else None
    if name in ("rsearch-gov", "rsearch-search", "rsearch-run", "rsearch-work", "wf-trace"):
        if resolved != os.path.join(SKILL, "bin", name):
            return False
        if name == 'rsearch-work':
            return (len(args) in (2, 3) and args[0] == 'list' and args[2:] in ([], ['--json'])
                    and os.path.realpath(os.path.join(cwd, args[1])) == root)
        if name == "wf-trace":
            return True  # the entire CLI is read-only
        if name == "rsearch-run":
            roots = [a for a in args if a not in ("--status", "--json")]
            return len(roots) == 1 and not roots[0].startswith("-") and os.path.realpath(os.path.join(cwd, roots[0])) == root
        subcommands = (("status", "proposals", "propose", "verify", "ack") if name == "rsearch-gov" else
                       ("context", "candidates", "lessons"))
        return (len(args) >= 2 and args[0] in subcommands and not args[1].startswith("-")
                and os.path.realpath(os.path.join(cwd, args[1])) == root)
    if name in _QUERY_READERS or name == "nvidia-smi":
        system_paths = {os.path.realpath(os.path.join(d, name)) for d in ("/bin", "/usr/bin")}
        if resolved in system_paths or (not found and exe == name):
            if name != "nvidia-smi" or not args or args == ["-L"]:
                return True
            if all(re.fullmatch(r"--(?:query-(?:gpu|compute-apps)=[\w.,]+|format=csv(?:,noheader|,nounits)*)", a)
                   for a in args):
                return True
    # Main may register exact, trusted platform query argv in rules/flower-queries.json.
    if not os.path.isabs(exe):
        return False
    path = _local_path(os.path.join(rules_dir(root), "flower-queries.json"), file=True)
    return argv in read_json(path, [])


def _check_query(root, cwd, cmd):
    if not isinstance(cmd, str) or not cmd.strip() or "\0" in cmd:
        raise GovError("missing or invalid Bash command")
    pos, argv = 0, []
    while pos < len(cmd):
        token = _QUERY_TOKEN.match(cmd, pos)
        if token is None:
            raise GovError("Flower Bash accepts literal query arguments only; use Write for the journal or drafts")
        if token.lastgroup == "join":
            if not _query_argv(root, cwd, argv):
                raise GovError("not an approved Flower query")
            argv = []
        elif token.lastgroup == "word":
            argv.extend(shlex.split(token.group(), comments=False))
        pos = token.end()
    if not _query_argv(root, cwd, argv):
        raise GovError("not an approved Flower query; Main can register an exact platform query in rules/flower-queries.json")


def flower_guard(root, event):
    """PreToolUse guard for Flower: reads, scoped governance calls, drafts and Main messaging."""
    root = os.path.realpath(root)
    if not isinstance(event, dict) or event.get("hook_event_name") != "PreToolUse":
        raise GovError("expected PreToolUse payload")
    name, args, cwd = event.get("tool_name"), event.get("tool_input"), event.get("cwd")
    if not isinstance(name, str) or not isinstance(args, dict):
        raise GovError("incomplete tool request")
    if name in FLOWER_PASS_TOOLS:
        return
    if name in ("Write", "Edit"):
        target = _resolve_in_project(root, args.get("file_path"), cwd)
        journal = os.path.join(control_dir(root), "FLOWER.md")
        drafts = os.path.join(proposals_dir(root), "drafts")
        if (target not in (journal, document(root, "FLOWER.md")) and not
                (os.path.dirname(target) == drafts and re.fullmatch(r"[^./][^/]*\.md", os.path.basename(target)))):
            raise GovError("flower may write only its FLOWER.md or drafts/*.md; use rsearch-gov propose/verify for decisions")
        return
    if name == "SendMessage":
        to = args.get("to")
        main_name = read_main_session(root)
        if not isinstance(to, str) or not to.strip():
            raise GovError("SendMessage requires a target session")
        if not main_name:
            raise GovError("no Main Agent session registered in runtime/main.json; persist proposal via rsearch-gov propose")
        if to != main_name:
            raise GovError("flower sends proposals only to Main Agent (%s), not directly to %s" % (main_name, to))
        return
    if name == "Bash":
        _check_query(root, cwd if isinstance(cwd, str) and os.path.isabs(cwd) else root, args.get("command"))
        return
    raise GovError("tool %s is outside the flower role" % name)


# --------------------------------------------------------------------------------------------------------- CLI

def _emit(data, as_json=False, lines=None):
    if as_json:
        print(json.dumps(data, ensure_ascii=False))
    else:
        for line in (lines or [json.dumps(data, ensure_ascii=False)]):
            print(line)


def main(argv=None):
    p = argparse.ArgumentParser(prog="rsearch-gov", description="Legislative governance for rsearch.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, *specs):
        sp = sub.add_parser(name)
        sp.add_argument("root")
        sp.add_argument("--json", action="store_true")
        for flags, kw in specs:
            sp.add_argument(*flags, **kw)
        return sp

    add("init-rules", (["--force"], {"action": "store_true"}))
    add("status")
    add("propose", (["--target"], {"required": True, "choices": PROPOSAL_TARGETS}),
        (["--title"], {"required": True}), (["--file"], {}), (["--body"], {}))
    add("proposals", (["--status"], {"default": "all"}))
    add("apply", (["--target"], {"required": True, "choices": RULE_TARGETS}),
        (["--summary"], {"required": True}), (["--file"], {}), (["--append"], {}),
        (["--append-file"], {}), (["--replace"], {"action": "store_true"}), (["--proposal"], {}))
    add("reject", (["proposal_id"], {}), (["--reason"], {"required": True}))
    add("verify", (["proposal_id"], {}), (["--verdict"], {"required": True, "choices": ["effective", "ineffective"]}),
        (["--evidence"], {"required": True}))
    add("ack", (["--role"], {}))
    add("flower-guard")

    a = p.parse_args(argv)
    try:
        root = os.path.realpath(a.root)
        if not os.path.isdir(root):
            raise GovError("%s is not a directory" % a.root)
        if a.cmd == "flower-guard":
            raw = sys.stdin.buffer.read((4 << 20) + 1)
            if len(raw) > (4 << 20):
                raise GovError("hook payload exceeds 4 MiB")
            flower_guard(root, json.loads(raw))
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "allow",
                "permissionDecisionReason": "rsearch flower guard: read-only/governance call permitted"}}, ensure_ascii=False))
            return 0
        if a.cmd == "init-rules":
            res = init_rules(root, force=a.force)
            _emit(res, a.json, [f"rules initialized (v{res['version']}): {res['rules_dir']}"])
        elif a.cmd == "status":
            res = gov_status(root)
            _emit(res, a.json, [
                f"rules: v{res['rules_version']} ({res['summary'] or 'none'})",
                f"open_proposals: {', '.join(res['open_proposals']) or 'none'} (total {res['total_proposals']})",
                f"main_session: {res['main_session'] or 'unregistered'}",
            ])
        elif a.cmd == "propose":
            if bool(a.file) == bool(a.body):
                raise GovError("specify exactly one of --file or --body")
            body = _read_input(a.file) if a.file is not None else a.body
            res = propose(root, a.target, a.title, body)
            _emit(res, a.json, [f"{res['id']}: {res['path']} (main_session: {res['main_session'] or 'unregistered'})"])
        elif a.cmd == "proposals":
            items = list_proposals(root, a.status)
            _emit({"proposals": items}, a.json,
                  [f"{x['id']} [{x.get('status')}] ({x.get('target')}) {x.get('title', '')} -> {x['path']}" for x in items]
                  or ["no proposals"])
        elif a.cmd == "apply":
            _require_main()
            sources = sum(x is not None for x in (a.file, a.append, a.append_file))
            if sources != 1:
                raise GovError("specify exactly one of --file, --append, or --append-file")
            if a.append is not None and _looks_like_file_path(a.append):
                raise GovError(f"--append expects inline text, not a file path ({a.append!r}); use --append-file instead")
            content = _read_input(a.file) if a.file is not None else None
            append = _read_input(a.append_file) if a.append_file is not None else a.append
            res = apply_rule(root, a.target, content=content, append=append,
                             summary=a.summary, proposal_id=a.proposal, replace=a.replace)
            _emit(res, a.json, [
                f"rules/{res['target']}.md -> v{res['version']} ({res['mode']}, {res['before_lines']}->{res['after_lines']} lines): {res['summary']}",
                f"notify: {', '.join(res['notify_sessions']) or 'none'}",
            ])
        elif a.cmd == "reject":
            res = reject_proposal(root, a.proposal_id, a.reason)
            _emit(res, a.json, [f"{res['id']} rejected: {res['reason']}"])
        elif a.cmd == "verify":
            res = verify_proposal(root, a.proposal_id, a.verdict, a.evidence)
            _emit(res, a.json, [f"{res['id']} verified ({res['verdict']}): {res['evidence']}"])
        elif a.cmd == "ack":
            env_role = os.environ.get("RSEARCH_ROLE", "")
            role = a.role or env_role
            if not role:
                raise GovError("specify --role or run inside an rsearch role session")
            if env_role and role != env_role:
                raise GovError("role %s cannot ack rules for %s" % (env_role, role))
            res = record_ack(root, role)
            _emit(res, a.json, [f"{res['role']} acked rules/{res['target']}.md at v{res['seen_version']}"])
        return 0
    except (ValueError, OSError, RecursionError) as exc:
        sys.stderr.write("rsearch-gov: %s\n" % exc)
        return 2 if a.cmd == "flower-guard" else 1


if __name__ == "__main__":
    sys.exit(main())
