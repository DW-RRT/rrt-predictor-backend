from typing import Any, Dict, List, Optional
from datetime import datetime, timezone
import json, os, uuid

from database import execute_sql, fetch_all, fetch_one
from rrt_weight_management import get_active_weight_row, normalise_weights
from rrt_weight_evaluation import load_evaluation_rows
from factor_analysis import get_native_weight_factor_report
from factor_analysis import get_factor_effectiveness_report
from adaptive_weight_recommendations import get_weight_recommendations
from simulator_engine import run_weight_simulation
from selection_intelligence import run_selection_intelligence_analysis

LEARNING_VERSION = "2.23.1"
MODEL_VERSION = "2.23.1"
AUTO_PROMOTION_ENABLED = False  # Promotion is controlled by promotion_engine.py; default deployment mode is shadow.
MIN_NATIVE_RACES = int(os.getenv("RRT_PROMOTION_MIN_NATIVE_RACES", "150"))
MIN_COMPLETED_RUNNERS = int(os.getenv("RRT_PROMOTION_MIN_COMPLETED_RUNNERS", "1200"))
MIN_OVERALL_IMPROVEMENT = float(os.getenv("RRT_PROMOTION_MIN_OVERALL_IMPROVEMENT", "1.0"))
MIN_TOP_WIN_IMPROVEMENT = float(os.getenv("RRT_PROMOTION_MIN_TOP_WIN_IMPROVEMENT", "0.0"))
MAX_EACH_WAY_DEGRADATION = float(os.getenv("RRT_PROMOTION_MAX_EACH_WAY_DEGRADATION", "1.5"))
MIN_STABILITY_INDEX = float(os.getenv("RRT_PROMOTION_MIN_STABILITY_INDEX", "70"))
REQUIRED_READY_CYCLES = int(os.getenv("RRT_PROMOTION_REQUIRED_READY_CYCLES", "2"))

PROMOTION_MODE = os.getenv("RRT_PROMOTION_MODE", "shadow").strip().lower()
AUTOMATIC_WEIGHT_CHANGES_ENABLED = PROMOTION_MODE == "live"



def _f(v: Any, d: float=0.0)->float:
    try: return d if v is None else float(v)
    except Exception: return d

def _i(v: Any, d: int=0)->int:
    try: return d if v is None else int(float(v))
    except Exception: return d

def _active_weight_row()->Dict[str,Any]:
    return get_active_weight_row()

def _normalise(weights: Dict[str,Any])->Dict[str,float]:
    return normalise_weights(weights)

def _candidate(weight_report: Dict[str,Any], factor_report=None)->Dict[str,float]:
    current=dict(weight_report["current_model_weights"])
    for r in weight_report.get("recommendations") or []:
        current[str(r["factor"])]=r["recommended_weight"]
    return normalise_weights(current)


NEW_FACTORS = ("class_change", "form_trend", "spell_prep")
ALL_FACTORS = ("last10", "win_place", "track_record", "distance_record", "track_distance", "track_condition", "trainer", "jockey", "trainer_jockey", "barrier", "weight", "market", "speed") + NEW_FACTORS


def _new_factor_report()->Dict[str,Any]:
    """Read-only 16-factor learning supplement; no production weight changes."""
    try:
        rows = fetch_all("""
            SELECT factor, COUNT(*) FILTER (WHERE score IS NOT NULL) AS available_rows,
                   COUNT(*) FILTER (WHERE score IS NOT NULL AND actual_position=1) AS winner_rows,
                   ROUND(AVG(score)::numeric,2) AS average_score,
                   ROUND(AVG(score) FILTER (WHERE actual_position=1)::numeric,2) AS winner_average_score
            FROM (
                SELECT actual_position, 'class_change' AS factor, class_change_score AS score
                FROM rrt_runner_factor_snapshots WHERE model_version IN ('2.23.0','2.23.1')
                UNION ALL
                SELECT actual_position, 'form_trend', form_trend_score
                FROM rrt_runner_factor_snapshots WHERE model_version IN ('2.23.0','2.23.1')
                UNION ALL
                SELECT actual_position, 'spell_prep', spell_prep_score
                FROM rrt_runner_factor_snapshots WHERE model_version IN ('2.23.0','2.23.1')
            ) x GROUP BY factor ORDER BY factor;
        """)
        found = {str(row.get('factor')): row for row in rows}
        return {'success': True, 'factor_count': 16,
                'factor_names': list(ALL_FACTORS),
                'new_factor_performance': [found.get(k, {'factor':k,'available_rows':0,'winner_rows':0}) for k in NEW_FACTORS],
                'note': 'Scores are captured pre-race. These descriptive aggregates are not proof of incremental predictive value.'}
    except Exception as error:
        return {'success': False, 'factor_count':16,'factor_names':list(ALL_FACTORS), 'error':str(error)}


def _dataset()->Dict[str,Any]:
    row=fetch_one("""SELECT COUNT(*) AS runner_rows, COUNT(*) FILTER (WHERE actual_position IS NOT NULL) AS completed_runner_rows,
        COUNT(DISTINCT meeting_id) AS meeting_count,
        COUNT(DISTINCT (meeting_id::text||'|'||COALESCE(race_number::text,''))) FILTER (WHERE actual_position IS NOT NULL AND model_version IN ('2.18.3','2.18.4','2.19.0','2.19.1','2.19.2','2.19.3','2.19.4','2.19.5a','2.19.5b','2.19.6','2.20.0','2.20.0a','2.20.1','2.21.0','2.22.0','2.22.1','2.22.2','2.23.0','2.23.1')) AS native_completed_races,
        MIN(meeting_date) AS first_meeting_date, MAX(meeting_date) AS latest_meeting_date FROM rrt_runner_factor_snapshots;""") or {}
    return {"source":"historical_factor_analysis_plus_native_capture","runner_rows":_i(row.get("runner_rows")),"completed_runner_rows":_i(row.get("completed_runner_rows")),"meeting_count":_i(row.get("meeting_count")),"native_completed_races":_i(row.get("native_completed_races")),"first_meeting_date":row.get("first_meeting_date"),"latest_meeting_date":row.get("latest_meeting_date"),"historical_learning_retained":True,"native_full_field_capture_active":True}

def _recent_ready_cycles()->int:
    row=fetch_one("""SELECT COUNT(*) AS count FROM (SELECT cycle_json FROM rrt_learning_cycles ORDER BY created_at DESC LIMIT %s) x
        WHERE COALESCE(cycle_json->'promotion_gate'->>'decision','')='Ready for Production';""",(REQUIRED_READY_CYCLES-1,)) or {}
    return _i(row.get("count"))

def _gate(dataset:Dict[str,Any], simulation:Dict[str,Any])->Dict[str,Any]:
    imp=simulation.get("improvement") or {}
    sens=simulation.get("sensitivity") or {}
    checks={
      "minimum_native_races": dataset.get("native_completed_races",0)>=MIN_NATIVE_RACES,
      "minimum_completed_runners": dataset.get("completed_runner_rows",0)>=MIN_COMPLETED_RUNNERS,
      "overall_improvement": _f(imp.get("overall_accuracy"))>=MIN_OVERALL_IMPROVEMENT,
      "top_win_not_degraded": _f(imp.get("top_win_strike_rate"))>=MIN_TOP_WIN_IMPROVEMENT,
      "each_way_within_tolerance": _f(imp.get("each_way_strike_rate"))>=-MAX_EACH_WAY_DEGRADATION,
      "stability": _f(sens.get("prediction_stability_index"),100)>=MIN_STABILITY_INDEX,
    }
    ready=all(checks.values())
    consecutive=_recent_ready_cycles()+1 if ready else 0
    return {"decision":"Ready for Production" if ready else "Monitor","checks":checks,"thresholds":{"min_native_races":MIN_NATIVE_RACES,"min_completed_runners":MIN_COMPLETED_RUNNERS,"min_overall_improvement":MIN_OVERALL_IMPROVEMENT,"min_top_win_improvement":MIN_TOP_WIN_IMPROVEMENT,"max_each_way_degradation":MAX_EACH_WAY_DEGRADATION,"min_stability_index":MIN_STABILITY_INDEX,"required_ready_cycles":REQUIRED_READY_CYCLES},"consecutive_ready_cycles":consecutive,"promotion_authorised":ready and consecutive>=REQUIRED_READY_CYCLES and AUTO_PROMOTION_ENABLED}

def _promote(*args, **kwargs):
    raise RuntimeError("Only the transactional Promotion Controller can activate production weights.")

def run_adaptive_learning_cycle(cycle_name:str="v2.23.1 autonomous adaptive learning cycle",save_result:bool=True)->Dict[str,Any]:
    """Generate and store the adaptive candidate without directly changing production weights.

    v2.23.1 separates candidate generation from promotion. When autonomous control is
    enabled, main.py passes the completed learning cycle to the Promotion Controller,
    which evaluates it through Simulator and Replay. The manual promotion endpoint is
    retained for diagnostics and controlled re-evaluation.
    """
    try:
      current=_active_weight_row(); native_rows=load_evaluation_rows()
      factors=get_factor_effectiveness_report(); weights=get_weight_recommendations(get_native_weight_factor_report(native_rows),current["weights_json"]); dataset=_dataset()
      if isinstance(factors, dict):
        factors["sixteen_factor_supplement"] = _new_factor_report()
        factors["factor_count"] = 16
        factors["factor_names"] = list(ALL_FACTORS)
        factors["analysis_version"] = LEARNING_VERSION
        factors["model_version"] = MODEL_VERSION
        factors["analysis_only"] = True
        factors["prediction_model_changed"] = False
      if isinstance(weights, dict):
        weights["recommendation_version"] = LEARNING_VERSION
        weights["analysis_only"] = True
        weights["prediction_model_changed"] = False
        weights["safety_note"] = f"v2.23.1 creates an adaptive candidate only. Promotion is evaluated separately by the Promotion Controller in {PROMOTION_MODE} mode."
      if not factors.get("success") or not weights.get("success"):
        return {"success":False,"learning_version":LEARNING_VERSION,"factor_report":factors,"weight_report":weights}
      selection=run_selection_intelligence_analysis(save_result=save_result)
      proposed=_candidate(weights, factors)
      sim=run_weight_simulation(test_weights=proposed,simulation_name="v2.23.1 adaptive candidate preview",notes="Candidate preview only; final promotion validation also requires Replay.",save_result=save_result,simulation_group="v2.23.1 adaptive-preview",_preloaded_rows=native_rows,_baseline_weights=current["weights_json"])
      cycle_id=f"learn-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
      result={"success":True,"provider":"PostgreSQL","learning_version":LEARNING_VERSION,"model_version":MODEL_VERSION,"cycle_id":cycle_id,"cycle_name":cycle_name,"generated_at":datetime.now(timezone.utc).isoformat(),"analysis_only":True,"weights_changed_by_this_cycle":False,"production_weights_active":True,"automatic_weight_changes_enabled":AUTOMATIC_WEIGHT_CHANGES_ENABLED,"promotion_controller":PROMOTION_MODE,"historical_learning_retained":True,"reconstructed_full_field_history_required":False,"native_full_field_capture_active":True,"dataset":dataset,"active_weight_set_before_cycle":current,"proposed_weights":proposed,"factor_report":factors,"weight_report":weights,"simulation_report":sim,"selection_report":selection,"promotion_gate":{"decision":"Pending Promotion Controller","promotion_authorised":False},"promotion":{"applied":False,"reason":"Candidate generation is complete. Autonomous control will pass this cycle to the Promotion Controller; /api/model/run-promotion-cycle remains available for controlled manual re-evaluation."},"safety_note":f"v2.23.1 learning generates candidates only. Promotion is handled separately by promotion_engine.py in {PROMOTION_MODE} mode; production weights change only when the Promotion Controller authorises and applies a candidate."}
      if save_result:
        execute_sql("""INSERT INTO rrt_learning_cycles(cycle_id,cycle_name,learning_version,model_version,dataset_json,factor_report_json,weight_report_json,simulation_report_json,selection_report_json,recommendations_json,cycle_json)
          VALUES(%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb);""",
          (cycle_id,cycle_name,LEARNING_VERSION,MODEL_VERSION,json.dumps(dataset,default=str),json.dumps(factors,default=str),json.dumps(weights,default=str),json.dumps(sim,default=str),json.dumps(selection,default=str),json.dumps(weights.get("recommendations") or [],default=str),json.dumps(result,default=str)))
      return result
    except Exception as e:
      return {"success":False,"provider":"PostgreSQL","learning_version":LEARNING_VERSION,"model_version":MODEL_VERSION,"error":str(e)}

def get_learning_cycle_report(cycle_id:Optional[str]=None)->Dict[str,Any]:
    row=fetch_one("SELECT cycle_json FROM rrt_learning_cycles WHERE cycle_id=%s;" if cycle_id else "SELECT cycle_json FROM rrt_learning_cycles ORDER BY created_at DESC LIMIT 1;",(cycle_id,) if cycle_id else ())
    return (row or {}).get("cycle_json") or {"success":False,"message":"No learning cycle found."}

def get_learning_cycle_history(limit:int=20)->Dict[str,Any]:
    rows=fetch_all("SELECT cycle_id,cycle_name,learning_version,model_version,cycle_json->'promotion_gate'->>'decision' AS decision,cycle_json->'promotion'->>'applied' AS promoted,created_at FROM rrt_learning_cycles ORDER BY created_at DESC LIMIT %s;",(max(1,min(limit,100)),))
    return {"success":True,"learning_version":LEARNING_VERSION,"cycle_count":len(rows),"cycles":rows}

def get_learning_recommendation_history(limit:int=100)->Dict[str,Any]:
    rows=fetch_all("SELECT cycle_id,factor,current_weight,recommended_weight,change_amount,expected_improvement,confidence_pct,status,rationale,created_at FROM rrt_factor_recommendations ORDER BY created_at DESC LIMIT %s;",(max(1,min(limit,500)),))
    return {"success":True,"learning_version":LEARNING_VERSION,"recommendation_count":len(rows),"recommendations":rows}

def get_adaptive_learning_summary()->Dict[str,Any]:
    summary=fetch_one("SELECT COUNT(*) AS cycle_count,MAX(created_at) AS latest_cycle_at FROM rrt_learning_cycles;") or {}
    active=_active_weight_row(); audit=fetch_one("SELECT COUNT(*) AS promotion_count,MAX(created_at) AS latest_promotion_at FROM rrt_weight_promotion_audit WHERE applied IS TRUE;") or {}
    return {"success":True,"learning_version":LEARNING_VERSION,"model_version":MODEL_VERSION,"factor_count":16,"factor_names":["last10","win_place","track_record","distance_record","track_distance","track_condition","trainer","jockey","trainer_jockey","barrier","weight","market","speed","class_change","form_trend","spell_prep"],"summary":summary,"sixteen_factor_supplement":_new_factor_report(),"active_weight_set":active,"automatic_weight_changes_enabled":AUTOMATIC_WEIGHT_CHANGES_ENABLED,"promotion_mode":PROMOTION_MODE,"promotion_summary":audit,"dataset":_dataset(),"weights_changed_by_this_request":False,"historical_learning_retained":True,"native_full_field_capture_active":True,"reconstructed_full_field_history_required":False}
