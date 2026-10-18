"""Claim transport checks, rule results, and running the active rules on a claim.

Rules run from data: each active rule has a spec in the rule database
(rule_engine.spec_store) that rule_engine.interpreter evaluates. See docs/RULE_ENGINE.md.
"""
import hashlib
import json
import logging
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path

from normalisation.schema_subset import validate as validate_claim_schema

from .catalogue import FieldCatalogue, ReferenceData
from .interpreter import Outcome, evaluate_rule, iso_date
from .spec_store import SpecStore, default_database, reference_seed_file
from .track_record import reference_version, track_record

logger = logging.getLogger(__name__)

# A result has no confidence of its own: baseline() gives it the rule's measured track record
# for that status (rule_engine.track_record), or leaves it null when the rule was never measured.
STATUSES={'PASS','FAIL','UNABLE_TO_ASSESS','NOT_APPLICABLE','NOT_IMPLEMENTED'}
def load_jsonl(path):
    with open(path,encoding='utf-8') as f:return [json.loads(line) for line in f if line.strip()]
def pointer(obj,path):
    for part in path.strip('/').split('/'):
        if path=='':return obj
        part=part.replace('~1','/').replace('~0','~')
        obj=obj[int(part)] if isinstance(obj,list) else obj[part]
    return obj
def valid_date(v):return iso_date(v)  # YYYY-MM-DD only, like the claim schema and the rule engine
CLAIM_SCHEMA=Path(__file__).resolve().parents[2]/'schemas'/'claim.schema.json'
@lru_cache(maxsize=1)
def claim_schema():return json.loads(CLAIM_SCHEMA.read_text(encoding='utf-8'))
def money(v):return Decimal(str(v)).quantize(Decimal('.01'),rounding=ROUND_HALF_UP)
def empty(v):return v is None or (isinstance(v,str) and not v.strip())
def make_result(c,r,status,paths,message,line_ids=None):
    return {'claim_id':c['claim_id'],'rule_id':r['rule_id'],'rule_version':r['version'],
            'status':status,'severity':r['severity'],'affected_line_ids':line_ids or [],
            'evidence':[{'path':p,'value':pointer(c,p)} for p in dict.fromkeys(paths)],
            'rule_source':r['source'],'explanation':message,
            'corrective_action':r['corrective_action'] if status in ('FAIL','UNABLE_TO_ASSESS') else '',
            'confidence':None,'confidence_kind':'not_probabilistic',
            'requires_human_review':status in ('FAIL','UNABLE_TO_ASSESS'),
            'method':'deterministic','review_status':'unreviewed'}


# --------------------------------------------------------------------------
# Running rules
# --------------------------------------------------------------------------

RULE_ERROR_MESSAGE = "This rule could not be evaluated safely for this claim; manual review is required."


def config(root, rules_db=None):
    """Load everything rule evaluation needs, from a backend root directory.

    rules_db is the rule spec database (default: CLAIMGUARD_RULES_DB, else
    <root>/outputs/rules.sqlite3); the reference specs are seeded into it.

    Keys:
      rules     the full rule catalogue (rules.json), active or not
      policies  raw policies.json, services: raw services.json
      reference reference data in the form the interpreter reads it
      fields    the claim field catalogue (from claim.schema.json)
      specs     rule_id -> StoredSpec, for the rules that may run
      inactive  rule_id -> why a catalogue rule does not run
    """
    root = Path(root)
    rules = json.loads((root / "rules" / "rules.json").read_text(encoding="utf-8"))
    reference = ReferenceData.load(root / "rules")
    fields = FieldCatalogue.from_backend_root(root)
    with SpecStore(rules_db or default_database(root), reference_seed_file(root)) as store:
        loaded = store.load_active(rules, fields)
    return {
        "rules": rules,
        "policies": reference.policies,
        "services": reference.services,
        "reference": reference,
        "fields": fields,
        "specs": loaded.active,
        "inactive": loaded.inactive,
        "root": root,
    }


def active_rules(cfg):
    return [rule for rule in cfg["rules"] if rule["rule_id"] in cfg["specs"]]


def rules_version(cfg):
    """Changes whenever an evaluation could: an active rule's version or spec, or the reference
    data. Two evaluations of the same claim under one rules version give the same results."""
    if "rules_version" not in cfg:
        parts = [[rule["rule_id"], rule.get("version"), cfg["specs"][rule["rule_id"]].spec_sha256] for rule in active_rules(cfg)]
        parts.append(list(reference_version(cfg["root"])) if "root" in cfg else None)
        cfg["rules_version"] = hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()[:16]
    return cfg["rules_version"]


def rule_track_record(cfg, rule_id):
    """How the active implementation of a rule was validated (None if never measured)."""
    records = cfg.setdefault("track_records", {})  # per loaded config: rebuilt when the rules change
    if rule_id not in records:
        rule = next((r for r in cfg["rules"] if r["rule_id"] == rule_id), None)
        stored = cfg["specs"].get(rule_id)
        records[rule_id] = (None if rule is None or stored is None or "root" not in cfg
                            else track_record(cfg["root"], rule, stored, cfg["reference"]))
    return records[rule_id]


def baseline(c, cfg):
    """Evaluate every active rule on one claim. Inactive rules are skipped.

    Each finding's confidence is its rule's measured track record for the status it gave."""
    results = []
    for rule in active_rules(cfg):
        result = run_rule(c, rule, cfg["specs"][rule["rule_id"]].spec, cfg["reference"])
        record = rule_track_record(cfg, rule["rule_id"])
        confidence = record.confidence(result["status"]) if record else None
        if confidence is not None:
            result["confidence"], result["confidence_kind"] = confidence, "uncalibrated"
        results.append(result)
    return results


def with_current_confidence(results, cfg):
    """Stored results with the confidence their rule has today (copies; the stored ones stay).

    A finding's confidence is its rule's track record, which can change after the result was
    stored (new measurement, new data). Only a result from the rule's current version (same
    rule_version and rule_source) is refreshed: one from an older version keeps its own."""
    rules = {rule["rule_id"]: rule for rule in cfg["rules"]}
    refreshed = []
    for result in results:
        rule = rules.get(result.get("rule_id")) if isinstance(result, dict) else None
        if rule is None or result.get("rule_version") != rule.get("version") or result.get("rule_source") != rule.get("source"):
            refreshed.append(result)
            continue
        record = rule_track_record(cfg, rule["rule_id"])
        confidence = record.confidence(result.get("status")) if record else None
        refreshed.append({**result, "confidence": confidence,
                          "confidence_kind": "uncalibrated" if confidence is not None else "not_probabilistic"})
    return refreshed


def deciding_paths(claim, rule_id, cfg):
    """The evidence paths that decided a rule's result on a claim (see interpreter.Outcome).

    Kept out of the result itself, whose shape is fixed by schemas/result.schema.json."""
    stored = cfg["specs"].get(rule_id)
    if stored is None:
        return []
    try:
        return evaluate_rule(stored.spec, claim, cfg["reference"]).deciding_paths
    except Exception:  # as run_rule: the result is UNABLE_TO_ASSESS and nothing decided it
        return []


def run_rule(claim, rule, spec, reference):
    """Evaluate one rule. Any failure becomes UNABLE_TO_ASSESS, never an exception."""
    try:
        outcome = evaluate_rule(spec, claim, reference)
    except Exception:  # one broken rule must never break the evaluation of a claim
        logger.exception("rule %s could not be evaluated", rule.get("rule_id"))
        outcome = Outcome(status="UNABLE_TO_ASSESS", message=RULE_ERROR_MESSAGE)
    result = make_result(claim, rule, outcome.status, [], outcome.message, outcome.affected_line_ids)
    evidence = outcome.evidence or [("/claim_id", claim["claim_id"])]
    result["evidence"] = [{"path": path, "value": value} for path, value in evidence]
    return result


def validate_transport(c):
    """Validate the documented teaching envelope, not clinical/FHIR conformity."""
    required=['schema_version','claim_id','invoice_number','patient_id','member_id','provider_id','payer_id','policy_id','diagnosis_code','submission_date','currency','total_amount','coverage','lines','authorizations','attachments','notes']
    if not isinstance(c,dict) or set(c)!=set(required):raise ValueError('Unexpected or missing envelope keys')
    for k in ('schema_version','claim_id','patient_id','provider_id','payer_id','policy_id','submission_date','currency','notes'):
        if not isinstance(c[k],str) or not c[k]:raise ValueError('Expected nonempty string: '+k)
    for k in ('invoice_number','member_id','diagnosis_code'):
        if c[k] is not None and not isinstance(c[k],str):raise ValueError(k)
    if not valid_date(c['submission_date']):raise ValueError('Invalid submission date')
    if not isinstance(c['lines'],list) or not c['lines']:raise ValueError('Expected nonempty lines')
    ids=[]
    for l in c['lines']:
        if set(l)!=set(('line_id','service_code','service_date','modifier','quantity','unit_price','net_amount','authorization_id')):raise ValueError('Line keys')
        if not isinstance(l['line_id'],str) or not l['line_id']:raise ValueError('line_id')
        ids.append(l['line_id'])
        for k in ('service_code','service_date','modifier','authorization_id'):
            if l[k] is not None and not isinstance(l[k],str):raise ValueError('Line string '+k)
        if l['service_date'] is not None and not valid_date(l['service_date']):raise ValueError('Invalid service date')
        for k in ('quantity','unit_price','net_amount'):
            if l[k] is not None and (isinstance(l[k],bool) or not isinstance(l[k],(int,float))):raise ValueError('Line number '+k)
    if len(ids)!=len(set(ids)):raise ValueError('Duplicate line ID')
    if not isinstance(c['coverage'],dict) or not isinstance(c['authorizations'],list) or not isinstance(c['attachments'],list):raise ValueError('Expected context structures')
    # Every field's type and date format, as the API checks on upload (total_amount, coverage,
    # authorizations and attachments included; no NaN or Infinity amounts).
    validate_claim_schema(c,claim_schema())
