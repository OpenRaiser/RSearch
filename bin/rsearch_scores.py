"""Interpret candidate receipts against their batch's saved specification, without changing them."""
import json
import os
import re

from rsearch_io import iter_records, read_json
from rsearch_lib import finite_number, record_dir, validate_spec

ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def spec_of(snapshot):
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
    except Exception:  # an unreadable snapshot supplies no primary
        return None


def score_fields(spec, receipt):
    """Execution status and KR targets are not measurements. Only the single primary row is."""
    primary = spec["evaluation"]["primary_kr"] if spec else None
    value, error = None, ""
    code = receipt.get("exit_code", 0)
    if receipt.get("status") != "completed":
        error = receipt.get("error") or "evaluation is %s" % receipt.get("status")
    elif type(code) is not int or code != 0:
        error = "checks ended with exit code %s" % code
    elif primary is None:
        error = "no primary KR in the batch's frozen search specification"
    else:
        rows = receipt.get("rows")
        matches = [r for r in rows if isinstance(r, dict) and r.get("id") == primary] if isinstance(rows, list) else []
        if len(matches) != 1:
            error = "expected one result for %s; got %d" % (primary, len(matches))
        else:
            row = matches[0]
            raw = row.get("value")
            if not row.get("closed"):
                value = (True if raw == "pass" and row.get("target") in (None, "") and row.get("met") is True
                         else finite_number(raw))
            if value is None:
                error = "%s returned %r, not a finite number or a passing boolean check" % (primary, raw)
    return {"primary_kr": primary, "primary_value": value, "score_valid": value is not None, "score_error": error}


def check_only(batch, receipt):
    """A successful check run for a goal explicitly locked without a search spec."""
    code = receipt.get("exit_code", 0)
    return ("search_spec" in batch and batch["search_spec"] is None and batch.get("search_spec_hash") is None
            and receipt.get("status") == "completed" and type(code) is int and code == 0)


def receipts_of(root, candidate_id):
    if isinstance(candidate_id, str) and ID.fullmatch(candidate_id):
        yield from iter_records(os.path.join(record_dir(root, "candidate-evidence"), candidate_id))


def _attempts(root, candidate, batch, spec):
    scope = {k: batch[k] for k in ("gate_version", "search_spec_hash") if k in batch}
    expected = dict(scope, candidate_id=candidate["id"], batch_id=candidate.get("batch_id"))
    for receipt in receipts_of(root, candidate["id"]):
        fields = score_fields(spec, receipt)
        mismatch = next((k for k, v in expected.items() if k in receipt
                         and (type(receipt[k]) is not type(v) or receipt[k] != v)), None)
        if mismatch:
            fields.update(score_valid=False, primary_value=None,
                          score_error="receipt does not match its batch or candidate: %s" % mismatch)
        yield scope | receipt | fields | {"check_only": not mismatch and check_only(batch, receipt)}


def candidate_results(root, batch_id=None):
    batches = {}
    for candidate in iter_records(record_dir(root, "candidates")):
        cid, bid = candidate.get("id"), candidate.get("batch_id")
        if not isinstance(cid, str) or not ID.fullmatch(cid) or (batch_id is not None and bid != batch_id):
            continue
        batch, spec = {}, None
        if isinstance(bid, str) and ID.fullmatch(bid):
            if bid not in batches:
                batch = read_json(os.path.join(record_dir(root, "batches"), bid + ".json")) or {}
                batches[bid] = batch, spec_of(batch.get("search_spec"))
            batch, spec = batches[bid]
        yield candidate, spec, _attempts(root, candidate, batch, spec)


def scored(attempts):
    return any(e["score_valid"] for e in attempts)


def score_summary(root):
    """Count distinct registered candidates with a measured primary, not completed attempts."""
    ids = {c["id"] for c, _, attempts in candidate_results(root) if scored(attempts)}
    return {"scored_candidates": len(ids)}
