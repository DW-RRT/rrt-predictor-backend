from __future__ import annotations

from datetime import datetime, timezone, date
import math
from typing import Any, Dict, Optional
import json
import os
import uuid

from database import execute_sql, fetch_all, fetch_one
from rrt_weight_management import get_active_weight_row, normalise_weights, validate_weights, promote_weights
from rrt_weight_evaluation import load_evaluation_rows
from factor_analysis import get_native_weight_factor_report
from adaptive_weight_recommendations import get_weight_recommendations
from factor_analysis import get_factor_effectiveness_report
from replay_engine import run_historical_replay
from selection_intelligence import run_selection_intelligence_analysis
from simulator_engine import run_weight_simulation

PROMOTION_VERSION = "2.23.1"
MODEL_VERSION = "2.23.1"

PROMOTION_MODE = os.getenv("RRT_PROMOTION_MODE", "shadow").strip().lower()
if PROMOTION_MODE not in {"off", "shadow", "live"}:
    PROMOTION_MODE = "shadow"

MIN_NATIVE_RACES = int(os.getenv("RRT_PROMOTION_MIN_NATIVE_RACES", "1000"))
MIN_COMPLETED_RUNNERS = int(os.getenv("RRT_PROMOTION_MIN_COMPLETED_RUNNERS", "8000"))
MIN_OVERALL_IMPROVEMENT = float(os.getenv("RRT_PROMOTION_MIN_OVERALL_IMPROVEMENT", "0.15"))
MIN_TOP1_IMPROVEMENT = float(os.getenv("RRT_PROMOTION_MIN_TOP1_IMPROVEMENT", "0.00"))
MIN_TOP4_IMPROVEMENT = float(os.getenv("RRT_PROMOTION_MIN_TOP4_IMPROVEMENT", "0.00"))
MIN_TOP5_IMPROVEMENT = float(os.getenv("RRT_PROMOTION_MIN_TOP5_IMPROVEMENT", "0.00"))
MAX_EACH_WAY_DEGRADATION = float(os.getenv("RRT_PROMOTION_MAX_EACH_WAY_DEGRADATION", "0.25"))
MAX_ROUGHIE_DEGRADATION = float(os.getenv("RRT_PROMOTION_MAX_ROUGHIE_DEGRADATION", "0.25"))
MIN_STABILITY_INDEX = float(os.getenv("RRT_PROMOTION_MIN_STABILITY_INDEX", "90.0"))
REQUIRED_SHADOW_PASSES = int(os.getenv("RRT_PROMOTION_REQUIRED_SHADOW_PASSES", "2"))


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return default if value is None or value == "" else float(value)
    except Exception:
        return default


def _int(value: Any, default: int = 0) -> int:
    try:
        return default if value is None or value == "" else int(float(value))
    except Exception:
        return default


def _normalise(weights: Dict[str, Any]) -> Dict[str, float]:
    return normalise_weights(weights)


def _active_weight_row() -> Dict[str, Any]:
    return get_active_weight_row()


def _dataset_summary() -> Dict[str, Any]:
    row = fetch_one(
        """
        SELECT COUNT(*) AS runner_rows,
               COUNT(*) FILTER (WHERE actual_position IS NOT NULL) AS completed_runner_rows,
               COUNT(DISTINCT meeting_id) FILTER (WHERE actual_position IS NOT NULL) AS completed_meetings,
               COUNT(DISTINCT (meeting_id::text || '|' || COALESCE(race_number::text, '')))
                   FILTER (WHERE actual_position IS NOT NULL) AS native_completed_races,
               MIN(meeting_date) FILTER (WHERE actual_position IS NOT NULL) AS first_meeting_date,
               MAX(meeting_date) FILTER (WHERE actual_position IS NOT NULL) AS latest_meeting_date
        FROM rrt_runner_factor_snapshots;
        """
    ) or {}
    return {
        "runner_rows": _int(row.get("runner_rows")),
        "completed_runner_rows": _int(row.get("completed_runner_rows")),
        "completed_meetings": _int(row.get("completed_meetings")),
        "native_completed_races": _int(row.get("native_completed_races")),
        "first_meeting_date": row.get("first_meeting_date"),
        "latest_meeting_date": row.get("latest_meeting_date"),
    }


def _candidate_weights(weight_report,active_weights,factor_report=None):
    candidate=validate_weights(active_weights)
    if not weight_report.get("success"):
        raise RuntimeError("Weight recommendation report failed.")
    for r in weight_report.get("recommendations") or []:
        candidate[str(r["factor"])]=r["recommended_weight"]
    return normalise_weights(candidate)


def _recent_shadow_passes(active_version=None,candidate_weights=None,fingerprint=None,latest_date=None):
    required_previous=max(0,REQUIRED_SHADOW_PASSES-1)
    if not required_previous: return 0
    rows=fetch_all("""SELECT decision,from_weight_set,proposed_weights_json,gate_json
        FROM rrt_weight_promotion_audit ORDER BY created_at DESC,id DESC LIMIT %s;""",(max(required_previous*10,20),))
    seen={fingerprint}
    consecutive=0
    last_date=str(latest_date or "")
    for row in rows:
        gate=row.get("gate_json") or {}
        if row.get("decision")!="Approved-Shadow" or row.get("from_weight_set")!=active_version or row.get("proposed_weights_json")!=candidate_weights or not gate.get("passed"):
            break
        previous=gate.get("holdout_fingerprint")
        previous_date=str(gate.get("holdout_last_date") or "")
        if not previous or not previous_date: break
        if previous in seen or previous_date>=last_date: continue
        consecutive+=1;seen.add(previous);last_date=previous_date
        if consecutive>=required_previous: break
    return consecutive


def _gate(dataset: Dict[str, Any], simulation: Dict[str, Any], replay: Dict[str, Any], active_version=None, candidate_weights=None) -> Dict[str, Any]:
    simulation_improvement = simulation.get("improvement") or {}
    replay_improvement = replay.get("improvement") or {}
    sensitivity = simulation.get("sensitivity") or {}

    sd = simulation.get("dataset") or {}
    rd = replay.get("dataset") or {}
    checks = {
        "prospective_holdout": bool(dataset.get("prospective_holdout")),
        "minimum_distinct_holdout_dates": _int(sd.get("distinct_dates"))>=10,
        "complete_16_factor_evaluations": sd.get("strict_new_factors") is True and rd.get("strict_new_factors") is True,
        "exact_evaluated_weights": simulation.get("test_weights")==candidate_weights and replay.get("candidate_weights")==candidate_weights and simulation.get("current_weights")==replay.get("production_weights"),
        "candidate_changes_weights": candidate_weights!=simulation.get("current_weights"),
        "successful_comparable_evaluations": bool(simulation.get("success") and replay.get("success") and sd.get("fingerprint") and sd.get("fingerprint") == rd.get("fingerprint") and sd.get("race_count") == rd.get("race_count") and sd.get("completed_runner_rows") == rd.get("runner_count")),
        "minimum_native_races": dataset.get("native_completed_races", 0) >= MIN_NATIVE_RACES,
        "minimum_completed_runners": dataset.get("completed_runner_rows", 0) >= MIN_COMPLETED_RUNNERS,
        "simulator_overall_improvement": _float(simulation_improvement.get("overall_accuracy")) >= MIN_OVERALL_IMPROVEMENT,
        "simulator_top1_not_degraded": _float(simulation_improvement.get("top1_win_strike_rate")) >= MIN_TOP1_IMPROVEMENT,
        "simulator_top4_not_degraded": _float(simulation_improvement.get("top4_winner_coverage_rate")) >= MIN_TOP4_IMPROVEMENT,
        "simulator_top5_not_degraded": _float(simulation_improvement.get("top5_winner_coverage_rate")) >= MIN_TOP5_IMPROVEMENT,
        "simulator_each_way_within_tolerance": _float(simulation_improvement.get("each_way_strike_rate")) >= -MAX_EACH_WAY_DEGRADATION,
        "simulator_roughie_within_tolerance": _float(simulation_improvement.get("roughie_strike_rate")) >= -MAX_ROUGHIE_DEGRADATION,
        "prediction_stability": _float(sensitivity.get("prediction_stability_index"), 100.0) >= MIN_STABILITY_INDEX,
        "replay_top1_not_degraded": _float(replay_improvement.get("top1_win_strike_rate")) >= MIN_TOP1_IMPROVEMENT,
        "replay_top4_not_degraded": _float(replay_improvement.get("top4_win_strike_rate")) >= MIN_TOP4_IMPROVEMENT,
        "replay_top5_not_degraded": _float(replay_improvement.get("top5_win_strike_rate")) >= MIN_TOP5_IMPROVEMENT,
        "replay_roughie_within_tolerance": _float(replay_improvement.get("roughie_win_strike_rate")) >= -MAX_ROUGHIE_DEGRADATION,
    }
    required_sim = ("overall_accuracy", "top1_win_strike_rate", "top4_winner_coverage_rate", "top5_winner_coverage_rate", "each_way_strike_rate", "roughie_strike_rate")
    required_replay = ("top1_win_strike_rate", "top4_win_strike_rate", "top5_win_strike_rate", "roughie_win_strike_rate")
    def valid_metric(v):
        try: return v is not None and math.isfinite(float(v))
        except (TypeError, ValueError): return False
    checks["complete_metrics"] = all(valid_metric(simulation_improvement.get(k)) for k in required_sim) and all(valid_metric(replay_improvement.get(k)) for k in required_replay) and valid_metric(sensitivity.get("prediction_stability_index"))
    passed = all(checks.values())
    consecutive_passes = _recent_shadow_passes(active_version,candidate_weights,sd.get("fingerprint"),sd.get("max_meeting_date")) + 1 if passed else 0
    live_authorised = (
        passed
        and consecutive_passes >= REQUIRED_SHADOW_PASSES
        and PROMOTION_MODE == "live"
    )
    decision = "Approved-Shadow" if passed else "Rejected"
    if live_authorised:
        decision = "Promoted"
    elif PROMOTION_MODE == "off":
        decision = "Controller-Off"

    return {
        "decision": decision,
        "holdout_fingerprint":sd.get("fingerprint"),
        "holdout_last_date":sd.get("max_meeting_date"),
        "passed": passed,
        "promotion_mode": PROMOTION_MODE,
        "live_promotion_authorised": live_authorised,
        "consecutive_shadow_passes": consecutive_passes,
        "required_shadow_passes": REQUIRED_SHADOW_PASSES,
        "checks": checks,
        "thresholds": {
            "minimum_native_races": MIN_NATIVE_RACES,
            "minimum_distinct_holdout_dates": 10,
            "minimum_completed_runners": MIN_COMPLETED_RUNNERS,
            "minimum_overall_improvement": MIN_OVERALL_IMPROVEMENT,
            "minimum_top1_improvement": MIN_TOP1_IMPROVEMENT,
            "minimum_top4_improvement": MIN_TOP4_IMPROVEMENT,
            "minimum_top5_improvement": MIN_TOP5_IMPROVEMENT,
            "maximum_each_way_degradation": MAX_EACH_WAY_DEGRADATION,
            "maximum_roughie_degradation": MAX_ROUGHIE_DEGRADATION,
            "minimum_stability_index": MIN_STABILITY_INDEX,
        },
    }


def _save_candidate(
    candidate_id: str,
    cycle_id: Optional[str],
    active: Dict[str, Any],
    candidate_weights: Dict[str, float],
    simulation: Dict[str, Any],
    replay: Dict[str, Any],
    gate: Dict[str, Any],
) -> None:
    status = "Approved" if gate.get("passed") else "Rejected"
    if PROMOTION_MODE == "shadow" and gate.get("passed"):
        status = "Shadow-Approved"
    if gate.get("live_promotion_authorised"):
        status = "Approved-Pending-Promotion"
    execute_sql(
        """
        INSERT INTO rrt_model_candidates(
            candidate_id, cycle_id, base_weight_set, status, weights_json,
            simulator_id, replay_id, gate_json, decision_reason, evaluated_at
        ) VALUES(%s,%s,%s,%s,%s::jsonb,%s,%s,%s::jsonb,%s,NOW())
        ON CONFLICT(candidate_id) DO UPDATE SET
            status=EXCLUDED.status,
            weights_json=EXCLUDED.weights_json,
            simulator_id=EXCLUDED.simulator_id,
            replay_id=EXCLUDED.replay_id,
            gate_json=EXCLUDED.gate_json,
            decision_reason=EXCLUDED.decision_reason,
            evaluated_at=NOW();
        """,
        (
            candidate_id,
            cycle_id,
            active.get("model_version"),
            status,
            json.dumps(candidate_weights),
            simulation.get("simulation_id"),
            replay.get("replay_id"),
            json.dumps(gate, default=str),
            "All gates passed." if gate.get("passed") else "One or more safety gates failed.",
        ),
    )


def run_promotion_cycle(
    cycle_id: Optional[str] = None,
    candidate_name: str = "v2.23.1 autonomous promotion candidate",
    save_result: bool = True,
) -> Dict[str, Any]:
    try:
        active = _active_weight_row()
        active_weights=validate_weights(active["weights_json"])
        activated=active.get("activated_at")
        if activated is None:
            raise RuntimeError("Active activation date missing.")
        cutoff=activated.date() if hasattr(activated,"date") else date.fromisoformat(str(activated)[:10])
        rows=load_evaluation_rows()
        training=[r for r in rows if r["meeting_date"]<=cutoff]
        # Future automatic candidates train on the fixed pre/activation-day
        # cohort. Their evaluation uses only later native captures scored by
        # this active set. Manual initial D activation is separate.
        holdout=[r for r in rows if r["meeting_date"]>cutoff and r.get("model_version")==MODEL_VERSION
                 and r.get("weight_set")==active["model_version"]]
        if not training:
            # Fresh installations only: split dates chronologically. Still
            # require future dates, completed fields and independent holdout.
            dates=sorted({r["meeting_date"] for r in holdout})
            if len(dates)>=2:
                cutoff=dates[max(0,int(len(dates)*.60)-1)]
                training=[r for r in holdout if r["meeting_date"]<=cutoff]
                holdout=[r for r in holdout if r["meeting_date"]>cutoff]
        factor_report=get_native_weight_factor_report(training)
        weight_report=get_weight_recommendations(factor_report,active_weights)
        selection_report=run_selection_intelligence_analysis(save_result=save_result)
        candidate_weights=_candidate_weights(weight_report,active_weights,factor_report)
        dataset=_dataset_summary()
        dataset.update({"training_runner_count":len(training),"training_cutoff":str(cutoff),
                        "holdout_runner_count":len(holdout),"holdout_dates":len({r["meeting_date"] for r in holdout}),
                        "prospective_holdout":bool(training and holdout and max(r["meeting_date"] for r in training)<min(r["meeting_date"] for r in holdout))})
        candidate_id=f"candidate-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}"
        simulation=run_weight_simulation(test_weights=candidate_weights,simulation_name=candidate_name,
            notes="Held-out matched native post-activation races; race-level ranking proxy.",
            save_result=save_result,simulation_group="v2.23.1 promotion-controller",
            _preloaded_rows=holdout,_baseline_weights=active_weights)
        replay=run_historical_replay(replay_name=candidate_name,test_weights=candidate_weights,
            save_result=save_result,include_selections=False,_preloaded_rows=holdout,_baseline_weights=active_weights)
        sd=simulation.get("dataset") or {};rd=replay.get("dataset") or {}
        evaluation_dataset=dict(dataset)
        evaluation_dataset["native_completed_races"]=min(_int(sd.get("race_count")),_int(rd.get("race_count")))
        evaluation_dataset["completed_runner_rows"]=min(_int(sd.get("completed_runner_rows")),_int(rd.get("runner_count")))
        gate=_gate(evaluation_dataset,simulation,replay,active["model_version"],candidate_weights)
        if save_result and not (simulation.get("postgres_history") or {}).get("success"):
            gate["checks"]["simulation_persisted"]=False
            gate.update({"passed":False,"live_promotion_authorised":False,"consecutive_shadow_passes":0,
                         "decision":"Rejected" if PROMOTION_MODE!="off" else "Controller-Off"})
        gate["training_cutoff"]=str(cutoff)
        gate["new_factor_live_enabled"]=PROMOTION_MODE=="live"
        gate["evaluation_scope"]="Race-level diagnostics; not actual meeting category or ROI validation."
        if not save_result:
            gate["live_promotion_authorised"]=False
            gate["decision"]="Analysis-Only"
        audit_id=f"promotion-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}"
        promotion={"applied":False,"reason":"Future candidate remains in evaluation; gate not authorised."}
        if save_result:
            _save_candidate(candidate_id,cycle_id,active,candidate_weights,simulation,replay,gate)
            if gate.get("live_promotion_authorised"):
                promotion=promote_weights(candidate_id,cycle_id,active,candidate_weights,gate,audit_id,
                                          simulation.get("simulation_id"),replay.get("replay_id"))
            else:
                execute_sql("""INSERT INTO rrt_weight_promotion_audit(
                    promotion_id,cycle_id,from_weight_set,to_weight_set,decision,gate_json,
                    previous_weights_json,proposed_weights_json,applied,rollback_available,candidate_id,simulator_id,replay_id)
                    VALUES(%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,FALSE,TRUE,%s,%s,%s);""",
                    (audit_id,cycle_id,active["model_version"],candidate_id,gate["decision"],json.dumps(gate,default=str),
                     json.dumps(active_weights),json.dumps(candidate_weights),candidate_id,simulation.get("simulation_id"),replay.get("replay_id")))
        else:
            audit_id=None

        return {
            "success": True,
            "provider": "PostgreSQL",
            "promotion_version": PROMOTION_VERSION,
            "model_version": MODEL_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "promotion_mode": PROMOTION_MODE,
            "automatic_weight_changes_enabled": PROMOTION_MODE == "live",
            "shadow_mode_active": PROMOTION_MODE == "shadow",
            "candidate_id": candidate_id,
            "cycle_id": cycle_id,
            "active_weight_set_before_cycle": active,
            "candidate_weights": candidate_weights,
            "dataset": dataset,
            "factor_report": factor_report,
            "weight_report": weight_report,
            "selection_report": selection_report,
            "simulation_report": simulation,
            "replay_report": replay,
            "promotion_gate": gate,
            "promotion": promotion,
            "audit_id": audit_id,
            "production_weights_changed": bool(promotion.get("applied")),
            "safety_note": "Shadow mode evaluates and records candidates but cannot alter production weights. Live promotion requires RRT_PROMOTION_MODE=live and every gate to pass.",
        }
    except Exception as error:
        return {
            "success": False,
            "provider": "PostgreSQL",
            "promotion_version": PROMOTION_VERSION,
            "model_version": MODEL_VERSION,
            "error": str(error),
        }


def get_promotion_status() -> Dict[str, Any]:
    active = _active_weight_row()
    latest_candidate = fetch_one(
        """
        SELECT candidate_id, cycle_id, base_weight_set, status, weights_json,
               simulator_id, replay_id, gate_json, decision_reason,
               created_at, evaluated_at, promoted_at
        FROM rrt_model_candidates
        ORDER BY created_at DESC
        LIMIT 1;
        """
    ) or {}
    audit = fetch_one(
        """
        SELECT COUNT(*) AS audit_count,
               COUNT(*) FILTER (WHERE applied IS TRUE) AS promotion_count,
               MAX(created_at) AS latest_decision_at
        FROM rrt_weight_promotion_audit;
        """
    ) or {}
    return {
        "success": True,
        "promotion_version": PROMOTION_VERSION,
        "model_version": MODEL_VERSION,
        "promotion_mode": PROMOTION_MODE,
        "automatic_weight_changes_enabled": PROMOTION_MODE == "live",
        "shadow_mode_active": PROMOTION_MODE == "shadow",
        "active_weight_set": active,
        "latest_candidate": latest_candidate,
        "audit_summary": audit,
        "thresholds": {
            "minimum_native_races": MIN_NATIVE_RACES,
            "minimum_distinct_holdout_dates": 10,
            "minimum_completed_runners": MIN_COMPLETED_RUNNERS,
            "minimum_overall_improvement": MIN_OVERALL_IMPROVEMENT,
            "minimum_top1_improvement": MIN_TOP1_IMPROVEMENT,
            "minimum_top4_improvement": MIN_TOP4_IMPROVEMENT,
            "minimum_top5_improvement": MIN_TOP5_IMPROVEMENT,
            "maximum_each_way_degradation": MAX_EACH_WAY_DEGRADATION,
            "maximum_roughie_degradation": MAX_ROUGHIE_DEGRADATION,
            "minimum_stability_index": MIN_STABILITY_INDEX,
            "required_shadow_passes": REQUIRED_SHADOW_PASSES,
        },
    }


def get_candidate_history(limit: int = 20) -> Dict[str, Any]:
    rows = fetch_all(
        """
        SELECT candidate_id, cycle_id, base_weight_set, status, weights_json,
               simulator_id, replay_id, gate_json, decision_reason,
               created_at, evaluated_at, promoted_at
        FROM rrt_model_candidates
        ORDER BY created_at DESC
        LIMIT %s;
        """,
        (max(1, min(limit, 100)),),
    )
    return {
        "success": True,
        "promotion_version": PROMOTION_VERSION,
        "candidate_count": len(rows),
        "candidates": rows,
    }
