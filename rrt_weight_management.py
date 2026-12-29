"""Canonical percentage weights and transactional v2.23.1 weight lifecycle."""
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from datetime import datetime, timezone
import json
import uuid

from database import get_db_connection, fetch_all

MODEL_VERSION = "2.23.1"
CORRECTION_ID = "2.23.1-config-d"
BENCHMARK_ID = "2.22.2-auto-20260917002844"
MIGRATION_AUDIT_ID = "v2.23.1-config-d-initial-activation"
FACTOR_KEYS = (
    "last10", "win_place", "track_record", "distance_record", "track_distance",
    "track_condition", "trainer", "jockey", "trainer_jockey", "barrier", "weight",
    "market", "speed", "class_change", "form_trend", "spell_prep",
)
NEW_FACTORS = FACTOR_KEYS[-3:]
NATIVE_16_VERSIONS = ("2.23.0", MODEL_VERSION)
CONFIG_D = dict(zip(FACTOR_KEYS, (
    3.94, 19.33, 0.05, 0.47, 3.52, 0.89, 15.98, 3.85,
    4.40, 2.19, 0.00, 21.14, 12.74, 0.00, 2.93, 8.57,
)))
BENCHMARK = dict(zip(FACTOR_KEYS, (
    15.11, 9.46, 6.60, 6.60, 6.60, 6.60, 5.66, 5.66,
    7.54, 1.85, 1.88, 17.01, 9.43, 0.0, 0.0, 0.0,
)))
ENGINE_KEYS = dict(zip(FACTOR_KEYS, (
    "recent_form_last10", "win_place", "track_record", "distance_record",
    "track_distance_record", "track_condition_record", "trainer_a2e", "jockey_a2e",
    "trainer_jockey_a2e_combo", "barrier", "weight_carried", "market_price",
    "speed_rating", "class_change", "form_trend", "spell_prep",
)))
BREAKDOWN_KEYS = dict(zip(FACTOR_KEYS, (
    "last10_form", "win_place", "track_record", "distance_record", "track_distance_record",
    "track_condition_record", "trainer", "jockey", "trainer_jockey", "barrier", "weight",
    "market_price", "speed_rating", "class_change", "form_trend", "spell_prep",
)))
FACTOR_SCORE_COLUMNS = {k: ("track_distance_record_score" if k=="track_distance" else k+"_score") for k in FACTOR_KEYS}


def decimal_value(value):
    if value is None or isinstance(value, bool):
        raise ValueError("Factor weights must be finite numbers.")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Factor weights must be finite numbers.") from exc
    if not result.is_finite() or result < 0:
        raise ValueError("Factor weights must be finite and nonnegative.")
    return result


def _numbers(weights, complete=True):
    if not isinstance(weights, dict) or set(weights)-set(FACTOR_KEYS):
        raise ValueError("Unexpected factor key or invalid weight dictionary.")
    if complete and set(weights)!=set(FACTOR_KEYS):
        raise ValueError("Active and promotion weights require all sixteen explicit factor keys.")
    return {k:decimal_value(v) for k,v in weights.items()}


def validate_weights(weights):
    """Validate, never silently rescale, a saved production percentage set."""
    nums=_numbers(weights)
    if sum(nums.values())!=Decimal("100") or any(v!=v.quantize(Decimal(".01")) for v in nums.values()):
        raise ValueError("Saved weights must total 100.00 and have at most two decimal places.")
    return {k:float(nums[k]) for k in FACTOR_KEYS}


def normalise_weights(weights, base=None):
    """Explicit research/candidate normalisation with deterministic cent rounding."""
    nums=_numbers(weights,complete=base is None)
    if base is not None:
        merged=_numbers(validate_weights(base))
        merged.update(nums)
        nums=merged
    total=sum(nums.values())
    if total<=0:
        raise ValueError("Candidate weight total must be positive.")
    exact={k:nums[k]*10000/total for k in FACTOR_KEYS}
    cents={k:int(v.to_integral_value(rounding=ROUND_FLOOR)) for k,v in exact.items()}
    order=sorted(FACTOR_KEYS,key=lambda k:-(exact[k]-cents[k]))
    for k in order[:10000-sum(cents.values())]:
        cents[k]+=1
    return validate_weights({k:cents[k]/100 for k in FACTOR_KEYS})


def engine_weights(weights):
    return {ENGINE_KEYS[k]:v/100 for k,v in validate_weights(weights).items()}


def get_active_weight_row():
    rows=fetch_all("""SELECT model_version,status,weights_json,source,notes,activated_at,
                       automatic_promotion,promoted_by_cycle_id,
                       EXISTS(SELECT 1 FROM rrt_weight_promotion_audit WHERE promotion_id='v2.23.1-config-d-initial-activation' AND applied IS TRUE) AS correction_applied
                       FROM rrt_model_weight_sets WHERE status='Active';""")
    if len(rows)!=1:
        raise RuntimeError("Exactly one active weight set is required. Run the v2.23.1 database initialisation.")
    row=dict(rows[0])
    if not row.get("correction_applied"):
        raise RuntimeError("v2.23.1 initial activation has not completed.")
    row["weights_json"]=validate_weights(row["weights_json"])
    return row


def get_rollback_weight_row():
    rows=fetch_all("""SELECT model_version,status,weights_json,source,notes,activated_at
                       FROM rrt_model_weight_sets WHERE status='Rollback';""")
    if len(rows)>1:
        raise RuntimeError("More than one rollback weight set.")
    if not rows:
        return {}
    row=dict(rows[0])
    row["weights_json"]=validate_weights(row["weights_json"])
    return row


def _lock(cur):
    # Serialises migration, promotion and rollback across workers/processes.
    # Lock existing rows/table, not just a process-local mutex.
    cur.execute("LOCK TABLE rrt_model_weight_sets IN SHARE ROW EXCLUSIVE MODE;")
    cur.execute("SELECT model_version,status,weights_json,activated_at FROM rrt_model_weight_sets WHERE status IN ('Active','Rollback') FOR UPDATE;")
    rows=cur.fetchall()
    active=[dict(r) for r in rows if r["status"]=="Active"]
    rollback=[dict(r) for r in rows if r["status"]=="Rollback"]
    if len(active)>1 or len(rollback)>1:
        raise RuntimeError("Ambiguous active/rollback weight sets; manual review required.")
    return (active[0] if active else {}),(rollback[0] if rollback else {})


def _audit(cur, audit_id, source, target, decision, old, new, gate, cycle_id=None,
           candidate_id=None, simulator_id=None, replay_id=None, rollback_available=True):
    cur.execute("""INSERT INTO rrt_weight_promotion_audit
        (promotion_id,cycle_id,from_weight_set,to_weight_set,decision,gate_json,
         previous_weights_json,proposed_weights_json,applied,rollback_available,
         candidate_id,simulator_id,replay_id)
        VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,TRUE,%s,%s,%s,%s);""",
        (audit_id,cycle_id,source,target,decision,json.dumps(gate,default=str),json.dumps(old),
         json.dumps(new),rollback_available,candidate_id,simulator_id,replay_id))


def apply_initial_weight_correction():
    """One-time, user-authorised activation. Does not repeat after a rollback."""
    with get_db_connection() as connection:
        with connection.cursor() as cur:
            active,rollback=_lock(cur)
            cur.execute("SELECT 1 FROM rrt_weight_promotion_audit WHERE promotion_id=%s AND applied IS TRUE;", (MIGRATION_AUDIT_ID,))
            if cur.fetchone():
                if not active:
                    raise RuntimeError("Correction was previously applied but no active set exists.")
                validate_weights(active["weights_json"])
                if rollback:
                    validate_weights(rollback["weights_json"])
                return {"success":True,"applied":False,"active_weight_set":active["model_version"],"rollback_weight_set":rollback.get("model_version"),"message":"Correction already applied; current production set retained."}
            cur.execute("SELECT 1 FROM rrt_model_weight_sets WHERE model_version=%s;",(CORRECTION_ID,))
            if cur.fetchone():
                raise RuntimeError("Correction ID exists without its activation audit; manual review required.")
            original=active.get("weights_json") or {}
            if active:
                # Only the exact audited benchmark may be superseded automatically.
                if active["model_version"]!=BENCHMARK_ID or set(original) not in (set(FACTOR_KEYS[:-3]),set(FACTOR_KEYS)):
                    raise RuntimeError("Production set differs from audited benchmark; activation halted.")
                expanded={**original,**{k:original.get(k,0) for k in NEW_FACTORS}}
                if validate_weights(expanded)!=BENCHMARK:
                    raise RuntimeError("Audited benchmark values changed; activation halted.")
            else:
                cur.execute("SELECT COUNT(*) AS n FROM rrt_model_weight_sets;")
                if cur.fetchone()["n"]:
                    raise RuntimeError("No active weight set in existing history; manual review required.")
            validate_weights(CONFIG_D)
            # Retain history and the exact prior scoring behaviour. Explicit zero
            # keys are added to the prior set; the raw original is saved in audit.
            cur.execute("UPDATE rrt_model_weight_sets SET status='Archive' WHERE status='Rollback';")
            if active:
                cur.execute("UPDATE rrt_model_weight_sets SET status='Rollback', weights_json=%s::jsonb WHERE model_version=%s;",
                            (json.dumps(BENCHMARK),BENCHMARK_ID))
            gate={"release":MODEL_VERSION,"configuration":"D","activation":"operator_authorised_initial_release",
                  "historical_research_only":True,"test_races":160,"test_dates":4,
                  "test_top1_pct":32.5,"test_top5_pct":79.375,
                  "automatic_gate_override_for_initial_release_only":True}
            cur.execute("""INSERT INTO rrt_model_weight_sets
                (model_version,status,weights_json,source,notes,activated_at,promotion_evidence_json,automatic_promotion)
                VALUES (%s,'Active',%s::jsonb,%s,%s,NOW(),%s::jsonb,FALSE);""",
                (CORRECTION_ID,json.dumps(CONFIG_D),"v2.23.1 operator-approved Configuration D",
                 "Stability-regularised research candidate. Explicit zero weights retained. Prior scoring set available for rollback.",json.dumps(gate)))
            _audit(cur,MIGRATION_AUDIT_ID,active.get("model_version"),CORRECTION_ID,
                   "Operator-Activated",original,CONFIG_D,gate,rollback_available=bool(active))
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_rrt_single_active_weight_set ON rrt_model_weight_sets(status) WHERE status='Active';")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_rrt_single_rollback_weight_set ON rrt_model_weight_sets(status) WHERE status='Rollback';")
            cur.execute("UPDATE rrt_model_versions SET active=FALSE WHERE active IS TRUE AND version<>%s;",(MODEL_VERSION,))
            cur.execute("""INSERT INTO rrt_model_versions(version,description,active)
                VALUES(%s,%s,TRUE) ON CONFLICT(version) DO UPDATE SET description=EXCLUDED.description, active=TRUE;""",
                (MODEL_VERSION,"Active Factor Weighting Correction — Configuration D"))
            return {"success":True,"applied":True,"active_weight_set":CORRECTION_ID,
                    "rollback_weight_set":active.get("model_version"),"active_weights":dict(CONFIG_D)}


def rollback_weights():
    with get_db_connection() as connection:
        with connection.cursor() as cur:
            active,rollback=_lock(cur)
            if not active or not rollback:
                return {"success":False,"message":"An active and rollback set are required."}
            old=validate_weights(active["weights_json"]); new=validate_weights(rollback["weights_json"])
            cur.execute("UPDATE rrt_model_weight_sets SET status='Archive' WHERE model_version=%s;",(active["model_version"],))
            cur.execute("UPDATE rrt_model_weight_sets SET status='Active',activated_at=NOW() WHERE model_version=%s;",(rollback["model_version"],))
            cur.execute("UPDATE rrt_model_weight_sets SET status='Rollback' WHERE model_version=%s;",(active["model_version"],))
            _audit(cur,"rollback-"+uuid.uuid4().hex,active["model_version"],rollback["model_version"],
                   "Operator-Rollback",old,new,{"release":MODEL_VERSION,"operator_rollback":True})
            return {"success":True,"message":"Production weights rolled back.","active_weight_set":rollback["model_version"],
                    "previous_weight_set":active["model_version"],"active_weights":new}


def promote_weights(candidate_id,cycle_id,expected_active,weights,gate,audit_id,simulator_id,replay_id):
    new=validate_weights(weights)
    if not gate.get("passed") or not gate.get("live_promotion_authorised") or not gate.get("checks") or not all(gate["checks"].values()):
        raise ValueError("Live promotion not authorised by complete gates.")
    with get_db_connection() as connection:
        with connection.cursor() as cur:
            active,rollback=_lock(cur)
            old=validate_weights(active.get("weights_json"))
            if active["model_version"]!=expected_active["model_version"] or old!=validate_weights(expected_active["weights_json"]):
                raise RuntimeError("Active weights changed during evaluation; candidate not promoted.")
            cur.execute("SELECT base_weight_set,weights_json FROM rrt_model_candidates WHERE candidate_id=%s FOR UPDATE;",(candidate_id,))
            candidate=cur.fetchone()
            if not candidate or candidate["base_weight_set"]!=active["model_version"] or validate_weights(candidate["weights_json"])!=new:
                raise RuntimeError("Stored candidate does not match evaluated candidate.")
            new_id=f"{MODEL_VERSION}-auto-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}"
            cur.execute("UPDATE rrt_model_weight_sets SET status='Archive' WHERE status='Rollback';")
            cur.execute("UPDATE rrt_model_weight_sets SET status='Rollback' WHERE status='Active';")
            cur.execute("""INSERT INTO rrt_model_weight_sets
                (model_version,status,weights_json,source,notes,activated_at,promoted_by_cycle_id,promotion_evidence_json,automatic_promotion)
                VALUES (%s,'Active',%s::jsonb,%s,%s,NOW(),%s,%s::jsonb,TRUE);""",
                (new_id,json.dumps(new),f"v{MODEL_VERSION} Promotion Controller","All configured safety gates passed.",cycle_id,json.dumps(gate,default=str)))
            cur.execute("UPDATE rrt_model_candidates SET status='Active',promoted_at=NOW() WHERE candidate_id=%s;",(candidate_id,))
            _audit(cur,audit_id,active["model_version"],new_id,"Promoted",old,new,gate,cycle_id,candidate_id,simulator_id,replay_id)
            return {"applied":True,"from_weight_set":active["model_version"],"to_weight_set":new_id,"rollback_available":True}


def score_from_components(row, weights):
    # Captured factors are rounded to 1dp, so replay is a close reconstruction,
    # not exact original unrounded production scoring.
    return round(sum(float(row[FACTOR_SCORE_COLUMNS[k]])*weights[k]/100 for k in FACTOR_KEYS),1)
