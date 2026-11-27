"""Shared paths, configuration, and search specification helpers for rsearch.

Layout of a project (PROJECT is the directory of one goal):
  PROJECT/.rsearch/OKR.md, okr/                  constitution: locked by okr-check lock
  PROJECT/.rsearch/rules/, proposals/            working rules: Flower proposes, Main Agent applies, hot-reloaded
  PROJECT/.rsearch/search.yaml                   search space: mutable by Worker, snapshotted per batch
  PROJECT/.rsearch/STATUS.md, JOURNAL.md, workers/<slug>.md, ADVISOR.md, FLOWER.md, LESSONS.md
  PROJECT/.rsearch/advice/, batches/, candidates/, candidate-evidence/, lessons/    search records (JSON)
  PROJECT/.rsearch/runtime/                      native session records, main.json, rule-ack/, settings, PAUSED
  PROJECT/.rsearch/state/runs/<id>/              locked versions (gates/<n>/), draft/, history, state
A legacy project with only PROJECT/OKR.md keeps its goal documents at the root and its state in ~/.rsearch.
"""
import hashlib
import json
import math
import os
import re

SKILL = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SPEC_NAMES = ("search.yaml", "search.json")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def finite_number(value):
    """Return a finite float for numeric/string readings, or None for booleans/nonfinite/text."""
    if type(value) not in (int, float, str):
        return None
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, OverflowError):
        return None


def control_dir(root):
    return os.path.join(os.path.realpath(root), ".rsearch")


def metadata_dir(root):
    """The directory holding OKR.md, okr/, search.yaml, STATUS.md, JOURNAL.md, ADVISOR.md, and FLOWER.md."""
    root = os.path.realpath(root)
    control = control_dir(root)
    if any(os.path.isfile(os.path.join(control, name)) for name in ("OKR.md",) + SPEC_NAMES):
        return control
    if os.path.isfile(os.path.join(root, "OKR.md")):
        return root
    return control


def document(root, name):
    return os.path.join(metadata_dir(root), name)


def record_dir(root, name):
    return os.path.join(control_dir(root), name)


def state_home(root):
    """Where okr-check keeps locked versions, history, and state."""
    if os.environ.get("RSEARCH_HOME"):
        return os.path.abspath(os.environ["RSEARCH_HOME"])
    root = os.path.realpath(root)
    if metadata_dir(root) == root:
        return os.path.expanduser("~/.rsearch")
    return os.path.join(control_dir(root), "state")


def run_id(root):
    return hashlib.sha256(os.path.realpath(root).encode("utf-8")).hexdigest()[:16]


def run_home(root):
    """Return the state directory of this run (checking legacy hashed homes if applicable)."""
    real = os.path.realpath(root)
    base = state_home(real)
    homes = [os.path.join(base, "runs", run_id(real))]
    for candidate in (os.path.abspath(root), real):
        legacy = os.path.join(base, "runs", hashlib.sha1(candidate.encode("utf-8")).hexdigest()[:12])
        if legacy not in homes:
            homes.append(legacy)
    for path in homes:
        if os.path.exists(os.path.join(path, "current")) or os.path.exists(os.path.join(path, "state.json")):
            return path
    return homes[0]


def gate(root):
    """Return (locked gate directory, version) or (None, 0) when nothing is locked."""
    home, current = run_home(root), ""
    cur_path = os.path.join(home, "current")
    if os.path.isfile(cur_path):
        try:
            with open(cur_path, encoding="utf-8") as f:
                current = f.read(64).strip()
        except OSError:
            pass
    if current.isdigit() and os.path.isfile(os.path.join(home, "gates", current, "OKR.md")):
        return os.path.join(home, "gates", current), int(current)
    return None, 0


def copies_dir(root):
    """Where candidate copies live: outside the project so a copy never nests inside another."""
    root = os.path.realpath(root)
    return os.path.join(os.path.dirname(root), ".rsearch-copies", run_id(root))


def session_logs(root):
    """Directories where Claude Code stores session transcripts for this project."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(root))
    bases = [os.environ.get("CLAUDE_CONFIG_DIR"), os.path.expanduser("~/.claude")]
    return [os.path.join(base, "projects", slug) for base in dict.fromkeys(b for b in bases if b)]


class ConfigError(ValueError):
    pass


def read_mapping(path):
    """Read one YAML or JSON file whose top level is a mapping. An empty file returns {}."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read(4 << 20)
        if path.endswith(".json"):
            data = json.loads(text)
        else:
            try:
                import yaml
            except ImportError as exc:
                raise ConfigError("PyYAML is needed to read %s (install it with pip install PyYAML)" % path) from exc
            data = yaml.safe_load(text)
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError("cannot read %s: %s" % (path, exc)) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError("%s must be a YAML or JSON mapping" % path)
    return data


def merge(base, override):
    out = dict(base)
    for k, v in override.items():
        out[k] = merge(out[k], v) if isinstance(out.get(k), dict) and isinstance(v, dict) else v
    return out


def load_config(root=None):
    """Load the skill's config.yaml (or RSEARCH_CONFIG) merged with PROJECT/.rsearch/config.{yaml,json}.
    No credential belongs in either file: sessions reuse Claude Code's existing login."""
    cfg = read_mapping(os.environ.get("RSEARCH_CONFIG") or os.path.join(SKILL, "config.yaml"))
    if root is not None:
        for name in ("config.yaml", "config.json"):
            if os.path.isfile(os.path.join(control_dir(root), name)):
                cfg = merge(cfg, read_mapping(os.path.join(control_dir(root), name)))
                break

    def section(name):
        if not isinstance(cfg.get(name), dict):
            raise ConfigError("config: %s must be a mapping" % name)
        return cfg[name]

    cfg.setdefault("flower", {})
    flower = section("flower")
    if flower.get("model") is None:
        flower["model"] = section("worker").get("model")
    flower.setdefault("effort", "high")
    flower.setdefault("interval_minutes", 20)

    for role in ("worker", "advisor", "flower"):
        part = section(role)
        if not isinstance(part.get("model"), str) or not part["model"].strip():
            raise ConfigError("config: %s.model is missing" % role)
        if part.get("effort") not in EFFORTS:
            raise ConfigError("config: %s.effort must be one of %s" % (role, ", ".join(EFFORTS)))
    advisor, workflow = cfg["advisor"], section("workflow")
    fallback = advisor.get("fallback")
    if fallback is not None:
        if not isinstance(fallback, dict) or not isinstance(fallback.get("model"), str) or not fallback["model"].strip():
            raise ConfigError("config: advisor.fallback needs a model (or remove advisor.fallback)")
        if fallback.setdefault("effort", advisor["effort"]) != advisor["effort"]:
            raise ConfigError("config: advisor.fallback.effort must equal advisor.effort (a session has one effort)")
    for name, key, low, high in (("advisor", "interval_minutes", 1, 1440), ("flower", "interval_minutes", 1, 1440),
                                 ("workflow", "max_agents_at_once", 1, 1000)):
        value = cfg[name].get(key)
        if type(value) is not int or not low <= value <= high:
            raise ConfigError("config: %s.%s must be a whole number from %d to %d" % (name, key, low, high))
    if workflow.get("size") not in ("small", "medium", "large", "unrestricted"):
        raise ConfigError("config: workflow.size must be small, medium, large or unrestricted")
    if cfg.get("permission_mode") not in ("dontAsk", "auto"):
        raise ConfigError("config: permission_mode must be dontAsk or auto")
    gateway = cfg.setdefault("gateway", {})
    if not isinstance(gateway, dict) or any(not isinstance(v, str) for v in gateway.values()):
        raise ConfigError("config: gateway.base_url and gateway.custom_headers must be text")
    project = os.path.realpath(root if root is not None else os.getcwd())
    trash = cfg.get("trash_dir")
    if trash is None:
        trash = project + ".rsearch-trash"
    elif not isinstance(trash, str) or "\0" in trash or not os.path.isabs(trash):
        raise ConfigError("config: trash_dir must be null (the project sibling) or an absolute path")
    if root is not None and os.path.commonpath([project, os.path.realpath(trash)]) == project:
        raise ConfigError("config: trash_dir must be outside the project: %s" % trash)
    cfg["trash_dir"] = trash
    return cfg


class SpecError(ValueError):
    pass


def spec_file(directory):
    found = [p for p in (os.path.join(directory, name) for name in SPEC_NAMES) if os.path.isfile(p)]
    if len(found) > 1:
        raise SpecError("%s has both search.yaml and search.json: keep one" % directory)
    return found[0] if found else None


def validate_spec(data, kr_ids=None, where="the search specification"):
    """Return the normalized search specification, or raise SpecError."""
    def fail(message):
        raise SpecError("%s: %s" % (where, message))

    def texts(value, name):
        if value is None:
            return []
        if not isinstance(value, list) or any(isinstance(v, (dict, list)) or v is None for v in value):
            fail("%s must be a list of plain values" % name)
        items = [" ".join(str(v).split()) for v in value]
        if any(not item for item in items) or len(set(items)) != len(items):
            fail("%s has an empty or repeated item" % name)
        return items

    def part(name):
        value = data.get(name)
        if value is not None and not isinstance(value, dict):
            fail("%s must be a mapping" % name)
        return value or {}

    if not isinstance(data, dict):
        fail("the top level must be a mapping")
    objective, space = part("objective"), part("search_space")
    directions = [d for d in ("maximize", "minimize") if str(objective.get(d) or "").strip()]
    if len(directions) != 1:
        fail("objective needs exactly one of maximize / minimize: the name of the main metric")
    if not space:
        fail("search_space needs at least one dimension, for example data_pipeline: [baseline, dedup]")
    dimensions = {}
    for name, options in space.items():
        dimensions[str(name)] = texts(options, "search_space.%s" % name)
        if not dimensions[str(name)]:
            fail("search_space.%s needs at least one option" % name)
    primary = str(part("evaluation").get("primary_kr") or "KR1")
    if not re.fullmatch(r"KR\d+", primary):
        fail("evaluation.primary_kr %r is not a KR name such as KR1" % primary)
    if kr_ids is not None and primary not in kr_ids:
        fail("evaluation.primary_kr %s is not a KR of the goal (%s)" % (primary, ", ".join(kr_ids)))
    maintenance = part("maintenance")
    every = maintenance.get("every_batches", 5)
    if isinstance(every, bool) or not isinstance(every, int) or every < 0:
        fail("maintenance.every_batches must be a whole number (0 = never)")
    if maintenance.get("enabled") is False:
        every = 0
    return {"objective": {"description": " ".join(str(objective.get("description") or "").split()),
                          directions[0]: " ".join(str(objective[directions[0]]).split()),
                          "constraints": texts(objective.get("constraints"), "objective.constraints")},
            "search_space": dimensions,
            "evaluation": {"primary_kr": primary},
            "maintenance": {"every_batches": every}}


def load_spec(directory, kr_ids=None):
    """Load and validate the search specification in a directory, or return None."""
    path = spec_file(directory)
    if not path:
        return None
    try:
        data = read_mapping(path)
    except ConfigError as exc:
        raise SpecError(str(exc)) from None
    return validate_spec(data, kr_ids, path)


def spec_text(spec, as_json=False):
    if as_json:
        return json.dumps(spec, ensure_ascii=False, sort_keys=True, indent=1) + "\n"
    import yaml
    return yaml.safe_dump(spec, sort_keys=False, allow_unicode=True)


def freeze_spec(src, dest, kr_ids):
    """Validate and freeze search.yaml as search.json inside a locked gate (if present)."""
    spec = load_spec(src, kr_ids)
    if spec is None:
        return None
    with open(os.path.join(dest, "search.json"), "w", encoding="utf-8") as f:
        f.write(spec_text(spec, as_json=True))
    return spec
