"""rsearch_lib: what the rsearch commands share. No model, no network.

  paths    where the files of one project live
  config   the runtime configuration: the skill's config.yaml, then PROJECT/.rsearch/config.yaml
  spec     the search specification: search.yaml, frozen as search.json in every locked version

Layout of a project (PROJECT is the directory of one goal):
  PROJECT/.rsearch/OKR.md, okr/, search.yaml     the goal, its check scripts, the search specification
  PROJECT/.rsearch/STATUS.md, JOURNAL.md, ADVISOR.md, LESSONS.md
  PROJECT/.rsearch/advice/, batches/, candidates/, candidate-evidence/, lessons/    search records (JSON)
  PROJECT/.rsearch/runtime/                      the two sessions: sessions.json, settings, PAUSED
  PROJECT/.rsearch/state/runs/<id>/              locked versions (gates/<n>/), draft/, history, state
A project that has only PROJECT/OKR.md (the older layout) keeps its goal documents at the root and its state in
~/.rsearch. Nothing is moved for it.
"""
import hashlib, json, os, re

SKILL = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SPEC_NAMES = ("search.yaml", "search.json")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


# ---------------------------------------------------------------------------------------------------- paths

def control_dir(root):
    return os.path.join(os.path.realpath(root), ".rsearch")


def metadata_dir(root):
    """The directory of OKR.md, okr/, search.yaml, STATUS.md, JOURNAL.md and ADVISOR.md."""
    root = os.path.realpath(root)
    control = control_dir(root)
    if any(os.path.isfile(os.path.join(control, name)) for name in ("OKR.md",) + SPEC_NAMES):
        return control
    return root if os.path.isfile(os.path.join(root, "OKR.md")) else control


def document(root, name):
    return os.path.join(metadata_dir(root), name)


def record_dir(root, name):
    return os.path.join(control_dir(root), name)


def state_home(root):
    if os.environ.get("RSEARCH_HOME"):
        return os.path.realpath(os.environ["RSEARCH_HOME"])
    if metadata_dir(root) == control_dir(root):
        return os.path.join(control_dir(root), "state")
    return os.path.realpath(os.path.expanduser("~/.rsearch"))


def run_id(root):
    return hashlib.sha256(os.path.realpath(root).encode()).hexdigest()[:16]


def run_home(root):
    """The state of the run of one project. The id comes from the real path at lock time. A project directory
    that was later replaced by a link is still found through the path as written."""
    base = state_home(root)
    homes = [os.path.join(base, "runs", hashlib.sha256(p.encode()).hexdigest()[:16])
             for p in dict.fromkeys((os.path.realpath(root), os.path.abspath(root)))]
    for home in homes:
        if os.path.isfile(os.path.join(home, "current")):
            return home
    return homes[0]


def gate(root):
    """-> (the directory of the locked version, its number), or (None, 0) when nothing is locked."""
    home, current = run_home(root), ""
    if os.path.isfile(os.path.join(home, "current")):           # a pipe or a device in its place must not block
        try:
            with open(os.path.join(home, "current"), encoding="utf-8") as f:
                current = f.read(64).strip()
        except OSError:
            pass
    if current.isdigit() and os.path.isfile(os.path.join(home, "gates", current, "OKR.md")):
        return os.path.join(home, "gates", current), int(current)
    return None, 0


def copies_dir(root):
    """The default place for the copies of candidates: next to the project, never inside it. Tools that scan
    the project would see copies inside it, and the working session cannot edit inside .rsearch."""
    return os.path.realpath(root) + ".rsearch-copies"


def session_logs(root):
    """The directories in which Claude Code keeps the transcripts of the sessions started in a project."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(root))
    bases = [os.environ.get("CLAUDE_CONFIG_DIR"), os.path.expanduser("~/.claude")]
    return [os.path.join(base, "projects", slug) for base in dict.fromkeys(b for b in bases if b)]


def write_text_atomic(path, text):
    """Replace a text file: a reader sees the old file or the new one, never a part."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d-%s.tmp" % (path, os.getpid(), os.urandom(3).hex())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


# --------------------------------------------------------------------------------------------------- config

class ConfigError(ValueError):
    pass


def read_mapping(path):
    """One YAML (or JSON) file whose top level is a mapping. An empty file is an empty mapping."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read(4 << 20)
        if path.endswith(".json"):
            data = json.loads(text)
        else:
            try:
                import yaml
            except ImportError:
                raise ConfigError("PyYAML is needed to read %s: pip install pyyaml" % path) from None
            data = yaml.safe_load(text)
    except ConfigError:
        raise
    except Exception as exc:                                    # OSError, a YAML error, a JSON error, bad UTF-8
        raise ConfigError("cannot read %s: %s" % (path, " ".join(str(exc).split())[:300])) from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError("%s: the top level must be a mapping" % path)
    return data


def merge(base, extra):
    result = dict(base)
    for key, value in extra.items():
        result[key] = merge(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else value
    return result


def load_config(root=None):
    """The skill's config.yaml (RSEARCH_CONFIG names another file). PROJECT/.rsearch/config.yaml overrides it key
    by key (config.json there is read when a project still has one). No credential belongs in either file: the
    sessions use the login that Claude Code already has."""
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

    for role in ("worker", "advisor"):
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
    for holder, key, low, high in ((advisor, "interval_minutes", 1, 1440), (workflow, "max_agents_at_once", 1, 1000)):
        value = holder.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ConfigError("config: %s must be a whole number from %d to %d" % (key, low, high))
    if workflow.get("size") not in ("small", "medium", "large", "unrestricted"):
        raise ConfigError("config: workflow.size must be small, medium, large or unrestricted")
    if cfg.get("permission_mode") not in ("dontAsk", "auto"):
        raise ConfigError("config: permission_mode must be dontAsk or auto")
    gateway = cfg.setdefault("gateway", {})
    if not isinstance(gateway, dict) or any(not isinstance(v, str) for v in gateway.values()):
        raise ConfigError("config: gateway.base_url and gateway.custom_headers must be text")
    if not isinstance(cfg.get("trash_dir"), str):
        raise ConfigError("config: trash_dir must be a path")
    cfg["trash_dir"] = os.path.abspath(os.path.expanduser(cfg["trash_dir"]))
    return cfg


# ----------------------------------------------------------------------------------------------------- spec

class SpecError(ValueError):
    pass


def spec_file(directory):
    found = [p for p in (os.path.join(directory, name) for name in SPEC_NAMES) if os.path.isfile(p)]
    if len(found) > 1:
        raise SpecError("%s has both search.yaml and search.json: keep one" % directory)
    return found[0] if found else None


def validate_spec(data, kr_ids=None, where="the search specification"):
    """-> the normalized specification. Raises SpecError with the first problem.

    objective    exactly one of maximize / minimize (the name of the main metric); description; constraints
    search_space dimension -> the options to try
    evaluation   primary_kr: the KR whose check gives the value of the main metric (default KR1)
    maintenance  every_batches: code maintenance is due after this many completed batches (default 5, 0 = never)
    The constraints are a declaration. What has to hold is a KR of the goal with its own check."""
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
        fail("search_space needs at least one dimension, for example  data_pipeline: [baseline, dedup]")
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
    """The specification in a directory (project documents, a draft or a locked version), or None."""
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
    return yaml.safe_dump(spec, allow_unicode=True, sort_keys=False, default_flow_style=False)


def freeze_spec(source_dir, gate_dir, kr_ids=None):
    """Write the specification of source_dir into a new locked version as search.json. -> it, or None."""
    spec = load_spec(source_dir, kr_ids)
    if spec is not None:
        with open(os.path.join(gate_dir, "search.json"), "w", encoding="utf-8") as f:
            f.write(spec_text(spec, as_json=True))
    return spec
