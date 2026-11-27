#!/usr/bin/env python3.12
"""PreToolUse guard for executive workers: blocks synchronous primary waits AND writes to
locked gates, rules, proposals, evidence, or control documents.
Exits 2 before the tool executes; never mutates or replays the command.
"""
import ast
import json
import os
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rsearch_lib import control_dir, document, run_home

MAX_FOREGROUND_MS = 120_000
_WAIT_INTENT = re.compile(
    r'^\s*(?:wait(?:ing)?\s+(?:for|until|then)\b|(?:poll|watch)\b.{0,60}\buntil\b|'
    r'(?:等待|等到|轮询直到).{0,50}(?:结果|结束|完成|回执|首步|释放|就绪|分配|进展))',
    re.I,
)
_PYTHON = re.compile(r'python(?:[23](?:\.\d+)?)?\Z')
_PY_WAIT = re.compile(r'\b(?:time\.sleep|asyncio\.sleep|wait_for(?:_completion|_result)?)\s*\(')
_PROTECTED_BASH_WRITE = re.compile(
    r'(?:>>?|tee\s|sed\s+-i|perl\s+-[a-z]*i|cp\s|mv\s|rm\s|chmod\s|truncate\s|write_text|open\s*\()'
    r'[^\n]{0,200}?(?:\.rsearch/(?:state|okr|rules|proposals|evidence)\b|/gates/\d+/|'
    r'\.rsearch/(?:OKR|STATUS|ADVISOR|FLOWER)\.md\b)',
    re.I,
)


def python_waits(source):
    if not re.search(r'\bsleep\b|\bwait_for', source):
        return False
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return bool(_PY_WAIT.search(source))
    loop = any(isinstance(n, (ast.For, ast.AsyncFor, ast.While)) for n in ast.walk(tree))
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        name = getattr(call.func, 'attr', None) or getattr(call.func, 'id', None)
        if name in ('wait_for', 'wait_for_completion', 'wait_for_result'):
            return True
        if name == 'sleep':
            seconds = getattr(call.args[0], 'value', None) if len(call.args) == 1 else None
            if loop or type(seconds) not in (int, float) or not 0 <= seconds <= 2:
                return True
    return False


def waits_for_result(command, depth=0):
    """Recognize common executed waits without scanning heredoc text or grep arguments."""
    if not re.search(r'sleep|wait|watch|tail|listen|poll', command, re.I):
        return False
    head, heredoc, body = command.partition('<<')
    lex = shlex.shlex(head, posix=True, punctuation_chars=';&|()\n')
    lex.whitespace = ' \t\r'
    lex.whitespace_split = True
    lex.commenters = ''
    try:
        tokens = list(lex)
    except ValueError:
        return False
    group = []
    for word in (*tokens, ';'):
        if not word or not all(ch in ';&|()\n' for ch in word):
            group.append(word)
            continue
        while group and (group[0] in ('do', 'then', 'exec', 'command', 'env', 'while', 'until', 'if', '!')
                         or re.match(r'^[A-Za-z_]\w*=', group[0])):
            group.pop(0)
        if group:
            exe, args = os.path.basename(group[0]), group[1:]
            if exe == 'sleep':
                if ('while' in tokens or 'until' in tokens or 'for' in tokens or len(args) != 1
                        or not re.fullmatch(r'(?:\d+(?:\.\d*)?|\.\d+)s?', args[0])
                        or float(args[0].rstrip('s')) > 2):
                    return True
            if exe in ('wait', 'inotifywait', 'watch'):
                return True
            if exe == 'tail' and any(x.startswith('--follow') or re.fullmatch(r'-[a-zA-Z]*[fF][a-zA-Z]*', x) for x in args):
                return True
            if (exe == 'rsearch-run' and '--wait' in args) or (exe == 'okr-check' and args[:1] == ['listen']):
                return True
            if exe in ('sh', 'bash', 'dash') and '-c' in args and depth < 2:
                if any(waits_for_result(s, depth + 1) for s in args[args.index('-c') + 1:][:1]):
                    return True
            if _PYTHON.fullmatch(exe):
                if '-c' not in args and not heredoc:
                    script = next((a for a in args if not a.startswith('-')), '')
                    if re.match(r'(?:wait_for_|poll_until_|watch_until_)', os.path.basename(script), re.I):
                        return True
                source = args[args.index('-c') + 1:][:1] if '-c' in args else ([body] if heredoc else [])
                if any(python_waits(s) for s in source):
                    return True
        group = []
    return False


def _protected_targets(root):
    ctrl = os.path.realpath(control_dir(root))
    dirs = [os.path.realpath(run_home(root))] + [
        os.path.realpath(os.path.join(ctrl, sub)) for sub in ('okr', 'rules', 'proposals', 'evidence')
    ]
    files = {os.path.realpath(document(root, name)) for name in ('OKR.md', 'STATUS.md', 'ADVISOR.md', 'FLOWER.md')}
    return dirs, files


def _path_is_protected(root, raw_path):
    if not isinstance(raw_path, str) or not raw_path.strip():
        return False
    p = raw_path if os.path.isabs(raw_path) else os.path.join(root, raw_path)
    resolved = os.path.realpath(p)
    dirs, files = _protected_targets(root)
    if resolved in files:
        return True
    return any(resolved == d or resolved.startswith(d + os.sep) for d in dirs)


def protected_write_violation(root, event):
    """Return an explanation if an executive worker tries to modify protected control/gate files."""
    role = os.environ.get('RSEARCH_ROLE', '')
    if role != 'worker' and not role.startswith('worker-'):
        return None
    name, args = event.get('tool_name'), event.get('tool_input')
    if not isinstance(args, dict):
        return None
    if name in ('Write', 'Edit', 'NotebookEdit'):
        raw = args.get('file_path') or args.get('notebook_path')
        if _path_is_protected(root, raw):
            return (f'rsearch: {role} cannot modify protected gate/control file ({raw}). '
                    'Locked OKR checks, rules, proposals, and status are maintained by Main Agent or Advisor.')
    if name == 'Bash':
        cmd = str(args.get('command') or '')
        if _PROTECTED_BASH_WRITE.search(cmd):
            return ('rsearch: Bash writes to protected control/locked directories '
                    '(.rsearch/state, gates, okr, rules, proposals, evidence) are blocked. '
                    'Log checker bugs in JOURNAL.md under "## Blockers" for Main/Advisor to fix via draft -> lock.')
    return None


def blocked(event):
    if not isinstance(event, dict) or event.get('hook_event_name') != 'PreToolUse':
        raise ValueError('expected PreToolUse event')
    if event.get('agent_id') or os.environ.get('RSEARCH_ROLE') != 'worker':
        return False
    name, args = event.get('tool_name'), event.get('tool_input')
    if name not in ('Bash', 'TaskOutput'):
        return False
    if not isinstance(args, dict):
        raise ValueError('missing tool input')
    if name == 'TaskOutput':
        return args.get('block', True) is not False
    if args.get('run_in_background') is True:
        return False
    budget = args.get('timeout', os.environ.get('BASH_DEFAULT_TIMEOUT_MS', MAX_FOREGROUND_MS))
    if type(budget) is str and budget.isascii() and budget.isdigit():
        budget = int(budget)
    return (type(budget) is not int or not 0 < budget <= MAX_FOREGROUND_MS
            or bool(_WAIT_INTENT.search(str(args.get('description') or '')))
            or waits_for_result(str(args.get('command') or '')))


def main(root):
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict) or event.get('hook_event_name') != 'PreToolUse':
            raise ValueError('expected PreToolUse event')
        violation = protected_write_violation(root, event)
        if violation:
            print(violation, file=sys.stderr)
            return 2
        if not blocked(event):
            return 0
    except (ValueError, TypeError, RecursionError):
        print('rsearch: cannot inspect primary tool request; it was not started.', file=sys.stderr)
        return 2
    root = Path(root)
    cli = shlex.quote(str(root))
    if (root / '.rsearch/runtime/work.pending').is_file():
        from rsearch_work import notice
        try:
            _, pending = notice(root)
            if pending:
                print(pending, file=sys.stderr)
        except (ValueError, OSError):
            pass
    print(f'Primary worker must not block in the foreground waiting for results; command was not executed. '
          f'Run `rsearch-work list {cli} --json` to check new orders, reuse an existing lane owner, or '
          'delegate independent work via `rsearch-run DIR --spawn <slug> --scope ...`. '
          'Short synchronous queries (<= 120s) are allowed; use Monitor, Bash(run_in_background=true), '
          'or TaskOutput(block=false) for waiting.', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1]))
