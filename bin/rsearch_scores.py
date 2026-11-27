"""Read-only interpretation of candidate receipts. A score measures a copy, not training/eval lane activity."""
import json
import os
import re
import time

from rsearch_lib import finite_number, record_dir, validate_spec

ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


def read_json(path, settle=False):
    """Read a JSON dict record, or None. settle=True retries briefly while another process writes."""
    for _ in range(100 if settle else 1):
        try:
            if not os.path.isfile(path):
                return None
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            pass
        if settle:
            time.sleep(0.005)
    return None


def records(directory):
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return
    for name in names:
        if name.endswith(".json") and not name.startswith("."):
            data = read_json(os.path.join(directory, name))
            if data:
                yield data


def spec_of(snapshot):
    """Parse the kept snapshot text, never the live file on disk."""
    text = snapshot.get("text") if isinstance(snapshot, dict) else None
    if not isinstance(text, str):
        return None
    try:
        try:
            data = json.loads(text)
        except ValueError:
            import yaml
            data = yaml.safe_load(text)
        return validate_spec(data)
    except Exception:
        return None


def _value(row):
    raw = row.get("value")
    if row.get("target") in (None, "") and row.get("met") is True and raw == "pass":
        return True
    return finite_number(raw)


def score_fields(spec, receipt):
    """Classify one attempt using only its process outcome and the primary row of its batch's spec."""
    primary = spec["evaluation"]["primary_kr"] if spec else None
    value, reason = None, ""
    if receipt.get("status") != "completed":
        reason = receipt.get("error") or "evaluation is %s" % receipt.get("status")
    elif receipt.get("exit_code", 0) != 0:
        reason = "checks ended with exit code %s" % receipt["exit_code"]
    elif primary is None:
        reason = "no primary KR in the batch's frozen search specification"
    else:
        rows = receipt.get("rows")
        matches = [r for r in rows if isinstance(r, dict) and r.get("id") == primary] if isinstance(rows, list) else []
        if len(matches) != 1:
            reason = "expected one result for %s; got %d" % (primary, len(matches))
        else:
            value = _value(matches[0])
            if value is None:
                reason = "%s returned %r, not a finite number or a passing boolean check" % (primary, matches[0].get("value"))
    return {"primary_kr": primary, "primary_value": value, "score_valid": value is not None, "score_error": reason}


def receipts_of(root, candidate_id):
    if isinstance(candidate_id, str) and ID.fullmatch(candidate_id):
        yield from records(os.path.join(record_dir(root, "candidate-evidence"), candidate_id))


def _evaluations(root, candidate, spec):
    for receipt in receipts_of(root, candidate["id"]):
        yield dict(receipt, **score_fields(spec, receipt))


def candidate_results(root, batch_id=None):
    """Yield each registered candidate, its batch spec, and its lazily interpreted attempts."""
    specs = {}
    for c in records(record_dir(root, "candidates")):
        batch = c.get("batch_id")
        if batch_id is not None and batch != batch_id:
            continue
        if not isinstance(c.get("id"), str) or not ID.fullmatch(c["id"]):
            continue
        spec = None
        if isinstance(batch, str) and ID.fullmatch(batch):
            if batch not in specs:
                kept = read_json(os.path.join(record_dir(root, "batches"), batch + ".json")) or {}
                specs[batch] = spec_of(kept.get("search_spec"))
            spec = specs[batch]
        yield c, spec, _evaluations(root, c, spec)


def scored(evaluations):
    return any(e["score_valid"] for e in evaluations)


def score_summary(root):
    """Count distinct candidates with a valid primary score, not attempts."""
    return {"scored_candidates": len({c["id"] for c, _, attempts in candidate_results(root) if scored(attempts)})}
