from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, timezone
import json
import uuid

from database import execute_sql, fetch_all, fetch_one
from rrt_weight_management import (CONFIG_D, BENCHMARK, get_active_weight_row,
    normalise_weights, validate_weights, score_from_components)
from rrt_weight_evaluation import load_evaluation_rows

REPLAY_VERSION = "2.23.1"
MODEL_VERSION = "2.23.1"

ROLLBACK_WEIGHTS = dict(BENCHMARK)
DEFAULT_WEIGHTS = dict(CONFIG_D)

FACTOR_COLUMNS = {
    "last10": "last10_score",
    "win_place": "win_place_score",
    "track_record": "track_record_score",
    "distance_record": "distance_record_score",
    "track_distance": "track_distance_record_score",
    "track_condition": "track_condition_score",
    "trainer": "trainer_score",
    "jockey": "jockey_score",
    "trainer_jockey": "trainer_jockey_score",
    "barrier": "barrier_score",
    "weight": "weight_score",
    "market": "market_score",
    "speed": "speed_score",
    "class_change": "class_change_score",
    "form_trend": "form_trend_score",
    "spell_prep": "spell_prep_score",
}


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return default if value is None or value == "" else float(value)
    except Exception:
        return default


def _normalise_weights(overrides=None,base=None):
    return normalise_weights(overrides or {},base=base if base is not None else get_active_weight_row()["weights_json"])


def _score(row,weights):
    return score_from_components(row,weights)


from simulator_engine import eligible_rows, dataset_fingerprint


def _dataset(min_meeting_date,max_meeting_date,model_version,strict=True):
    return load_evaluation_rows(min_meeting_date,max_meeting_date,model_version)


def _race_key(row: Dict[str, Any]) -> Tuple[Any, Any]:
    return row.get("meeting_id"), row.get("race_number")


def _metrics(groups: Dict[Tuple[Any, Any], List[Dict[str, Any]]], score_key: str) -> Dict[str, Any]:
    races = 0
    top1_hits = top4_win_hits = top5_win_hits = top4_place_hits = roughie_hits = 0
    roughie_races = 0
    winner_rank_bands = {"top_4": 0, "rank_5": 0, "ranks_6_8": 0, "ranks_9_12": 0, "ranks_13_20": 0, "outside_top_20": 0}
    selections: List[Dict[str, Any]] = []
    for key, runners in groups.items():
        ranked = sorted(runners, key=lambda r: (_float(r.get(score_key)), -_float(r.get("market_price"),9999),str(r.get("runner_key") or "")), reverse=True)
        if not ranked:
            continue
        races += 1
        top4 = ranked[:4]
        top5 = ranked[:5]
        winner = next((r for r in runners if int(_float(r.get("actual_position"), 999)) == 1), None)
        if winner is not None:
            winner_rank = next((idx + 1 for idx, r in enumerate(ranked) if r.get("runner_key") == winner.get("runner_key")), 999)
            if winner_rank <= 4: winner_rank_bands["top_4"] += 1
            elif winner_rank == 5: winner_rank_bands["rank_5"] += 1
            elif winner_rank <= 8: winner_rank_bands["ranks_6_8"] += 1
            elif winner_rank <= 12: winner_rank_bands["ranks_9_12"] += 1
            elif winner_rank <= 20: winner_rank_bands["ranks_13_20"] += 1
            else: winner_rank_bands["outside_top_20"] += 1
        top1_hit = int(_float(ranked[0].get("actual_position"), 999)) == 1
        win_hit = winner is not None and winner.get("runner_key") in {r.get("runner_key") for r in top4}
        top5_win_hit = winner is not None and winner.get("runner_key") in {r.get("runner_key") for r in top5}
        place_hit = any(1 <= int(_float(r.get("actual_position"), 999)) <= 3 for r in top4)
        top1_hits += int(top1_hit); top4_win_hits += int(win_hit); top5_win_hits += int(top5_win_hit); top4_place_hits += int(place_hit)
        # v2.20.0: shortlist ranks 5-20, then use a distinct roughie/value profile.
        top_20 = ranked[:20]
        roughie_pool = top_20[4:20]
        for candidate in roughie_pool:
            price = _float(candidate.get("market_price"), 0.0)
            value = 75.0 if 7 <= price <= 20 else 65.0 if 20 < price <= 40 else 50.0 if price > 40 else 35.0
            candidate["value_index"] = (
                _float(candidate.get(score_key), 50.0) * 0.28
                + _float(candidate.get("last10_score"), 50.0) * 0.18
                + _float(candidate.get("speed_score"), 50.0) * 0.16
                + _float(candidate.get("win_place_score"), 50.0) * 0.14
                + _float(candidate.get("track_record_score"), 50.0) * 0.09
                + value * 0.15
            )
        roughies = sorted(roughie_pool, key=lambda r: _float(r.get("value_index")), reverse=True)[:4]
        roughie_hit = False
        if roughies:
            roughie_races += 1
            roughie_hit = any(1 <= int(_float(r.get("actual_position"), 999)) <= 3 for r in roughies)
            roughie_hits += int(roughie_hit)
        selections.append({
            "meeting_id": key[0], "race_number": ranked[0].get("race_number"), "track": ranked[0].get("track"),
            "meeting_date": ranked[0].get("meeting_date"), "top_selection": ranked[0].get("runner_name"),
            "top_selection_score": round(_float(ranked[0].get(score_key)), 2), "top_selection_position": ranked[0].get("actual_position"),
            "winner": winner.get("runner_name") if winner else None, "top1_hit": top1_hit, "top4_win_hit": win_hit, "top5_win_hit": top5_win_hit,
            "top4_place_hit": place_hit, "roughie_hit": roughie_hit,
        })
    pct = lambda hits, total: round((hits / total * 100.0), 2) if total else 0.0
    return {
        "race_count": races, "top1_win_hits": top1_hits, "top1_win_strike_rate": pct(top1_hits, races),
        "top4_win_hits": top4_win_hits, "top4_win_strike_rate": pct(top4_win_hits, races),
        "top5_win_hits": top5_win_hits, "top5_win_strike_rate": pct(top5_win_hits, races),
        "top5_incremental_gain_vs_top4": round(pct(top5_win_hits, races) - pct(top4_win_hits, races), 2),
        "top4_place_hits": top4_place_hits, "top4_place_strike_rate": pct(top4_place_hits, races),
        "roughie_eligible_races": roughie_races, "roughie_win_hits": roughie_hits,
        "roughie_win_strike_rate": pct(roughie_hits, roughie_races),
        "winner_rank_bands": {k: {"count": v, "rate": pct(v, races)} for k, v in winner_rank_bands.items()},
        "selections": selections,
    }


def run_historical_replay(
    replay_name: str = "v2.23.1 production-versus-candidate replay",
    test_weights: Optional[Dict[str, Any]] = None,
    min_meeting_date: Optional[str] = None,
    max_meeting_date: Optional[str] = None,
    model_version: Optional[str] = None,
    roughie_min_price: float = 7.0,
    roughie_min_market_rank: int = 5,
    save_result: bool = True,
    include_selections: bool = False,
    _preloaded_rows=None, _baseline_weights=None,
) -> Dict[str, Any]:
    try:
        current_weights = validate_weights(_baseline_weights) if _baseline_weights is not None else get_active_weight_row()["weights_json"]
        weights = _normalise_weights(test_weights or current_weights,base=current_weights)
        source = _preloaded_rows if _preloaded_rows is not None else _dataset(min_meeting_date,max_meeting_date,model_version)
        rows = [dict(r) for r in eligible_rows(source)]
        groups: Dict[Tuple[Any, Any], List[Dict[str, Any]]] = {}
        strict=True
        if not rows:
            return {"success": False, "error": "No eligible completed races", "dataset": {"runner_count": 0, "race_count": 0, "strict_new_factors": strict}}
        for row in rows:
            row["current_score"] = _score(row, current_weights)
            row["replay_score"] = _score(row, weights)
            groups.setdefault(_race_key(row), []).append(row)
        current = _metrics(groups, "current_score")
        replay = _metrics(groups, "replay_score")
        improvement = {
            key: round(_float(replay.get(key)) - _float(current.get(key)), 2)
            for key in ["top1_win_strike_rate", "top4_win_strike_rate", "top5_win_strike_rate", "top5_incremental_gain_vs_top4", "top4_place_strike_rate", "roughie_win_strike_rate"]
        }
        replay_id = f"replay-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
        result = {
            "success": True, "provider": "PostgreSQL", "replay_version": REPLAY_VERSION,
            "replay_id": replay_id, "replay_name": replay_name, "analysis_only": True,
            "production_weights_changed": False, "model_version": model_version or MODEL_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "dataset": {"fingerprint": dataset_fingerprint(rows), "strict_new_factors": strict, "runner_count": len(rows), "race_count": len(groups), "meeting_count": len({r.get('meeting_id') for r in rows}), "distinct_dates":len({r["meeting_date"] for r in rows}),"scope":"native matched 16-factor race-level diagnostic",
                        "min_meeting_date": min((r.get("meeting_date") for r in rows if r.get("meeting_date") is not None), default=None),
                        "max_meeting_date": max((r.get("meeting_date") for r in rows if r.get("meeting_date") is not None), default=None)},
            "production_weights": current_weights, "candidate_weights": weights, "weight_units": "percent",
            "roughie_rules": {"method": "value_ranked_from_meeting_ranks_5_to_20", "thresholds_applied": False, "top_20_framework": True},
            "current_metrics": {k: v for k, v in current.items() if k != "selections"},
            "replay_metrics": {k: v for k, v in replay.items() if k != "selections"},
            "improvement": improvement,
            "recommendation": "Review replay evidence only; do not alter production weights automatically.",
        }
        if include_selections:
            result["current_selections"] = current["selections"]
            result["replay_selections"] = replay["selections"]
        if save_result:
            execute_sql(
                """INSERT INTO rrt_replay_runs
                (replay_id, replay_name, replay_version, model_version, min_meeting_date, max_meeting_date,
                 dataset_runner_count, dataset_race_count, dataset_meeting_count, current_weights_json,
                 replay_weights_json, current_metrics_json, replay_metrics_json, improvement_json, replay_json)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb);""",
                (replay_id, replay_name, REPLAY_VERSION, model_version or MODEL_VERSION, result["dataset"].get("min_meeting_date"), result["dataset"].get("max_meeting_date"),
                 len(rows), len(groups), len({r.get('meeting_id') for r in rows}), json.dumps(current_weights),
                 json.dumps(weights), json.dumps(result["current_metrics"]), json.dumps(result["replay_metrics"]),
                 json.dumps(improvement), json.dumps(result, default=str)),
            )
        return result
    except Exception as error:
        return {"success": False, "provider": "PostgreSQL", "replay_version": REPLAY_VERSION, "error": str(error)}


def get_replay_report(replay_id: Optional[str] = None) -> Dict[str, Any]:
    try:
        row = fetch_one(
            "SELECT replay_json FROM rrt_replay_runs WHERE replay_id = %s;" if replay_id else
            "SELECT replay_json FROM rrt_replay_runs ORDER BY created_at DESC LIMIT 1;",
            (replay_id,) if replay_id else (),
        )
        if not row:
            return {"success": False, "replay_version": REPLAY_VERSION, "message": "No replay run found."}
        return row.get("replay_json") or {}
    except Exception as error:
        return {"success": False, "replay_version": REPLAY_VERSION, "error": str(error)}


def get_replay_history(limit: int = 20) -> Dict[str, Any]:
    try:
        rows = fetch_all(
            """SELECT replay_id, replay_name, replay_version, model_version, min_meeting_date, max_meeting_date,
                      dataset_runner_count, dataset_race_count, dataset_meeting_count, improvement_json, created_at
               FROM rrt_replay_runs ORDER BY created_at DESC LIMIT %s;""", (max(1, min(limit, 100)),)
        )
        return {"success": True, "provider": "PostgreSQL", "replay_version": REPLAY_VERSION, "run_count": len(rows), "runs": rows}
    except Exception as error:
        return {"success": False, "replay_version": REPLAY_VERSION, "error": str(error)}


def get_replay_summary() -> Dict[str, Any]:
    try:
        summary = fetch_one("""SELECT COUNT(*) AS replay_count, MAX(created_at) AS latest_replay_at,
            ROUND(AVG((improvement_json->>'top1_win_strike_rate')::numeric),2) AS avg_top1_improvement,
            ROUND(AVG((improvement_json->>'top4_win_strike_rate')::numeric),2) AS avg_top4_win_improvement,
            ROUND(AVG((improvement_json->>'top4_place_strike_rate')::numeric),2) AS avg_top4_place_improvement
            FROM rrt_replay_runs;""") or {}
        return {"success": True, "provider": "PostgreSQL", "replay_version": REPLAY_VERSION, "summary": summary,
                "analysis_only": True, "production_weights_changed": False}
    except Exception as error:
        return {"success": False, "replay_version": REPLAY_VERSION, "error": str(error)}
