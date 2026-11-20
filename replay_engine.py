from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, timezone
import json
import uuid

from database import execute_sql, fetch_all, fetch_one

REPLAY_VERSION = "2.23.0"
MODEL_VERSION = "2.23.0"

ROLLBACK_WEIGHTS: Dict[str, float] = {
    "last10": 0.15,
    "win_place": 0.08,
    "track_record": 0.08,
    "distance_record": 0.09,
    "track_distance": 0.09,
    "track_condition": 0.12,
    "trainer": 0.10,
    "jockey": 0.08,
    "trainer_jockey": 0.12,
    "barrier": 0.04,
    "weight": 0.02,
    "market": 0.03,
    "speed": 0.0,
    "class_change": 0.0, "form_trend": 0.0, "spell_prep": 0.0,
}

DEFAULT_WEIGHTS: Dict[str, float] = {
    "last10": 0.15,
    "win_place": 0.09,
    "track_record": 0.08,
    "distance_record": 0.08,
    "track_distance": 0.08,
    "track_condition": 0.08,
    "trainer": 0.07,
    "jockey": 0.07,
    "trainer_jockey": 0.09,
    "barrier": 0.04,
    "weight": 0.03,
    "market": 0.14,
    "speed": 0.0,
    "class_change": 0.0, "form_trend": 0.0, "spell_prep": 0.0,
}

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


def _normalise_weights(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    weights = dict(DEFAULT_WEIGHTS)
    for key, value in (overrides or {}).items():
        if key in weights and value is not None:
            parsed = _float(value, weights[key])
            if parsed < 0:
                raise ValueError(f"Replay weight '{key}' cannot be negative.")
            weights[key] = parsed
    total = sum(weights.values())
    if total <= 0:
        raise ValueError("Replay weights must have a positive total.")
    return {key: round(value / total, 8) for key, value in weights.items()}


def _score(row: Dict[str, Any], weights: Dict[str, float]) -> float:
    return round(sum(_float(row.get(column), 50.0) * weights[key] for key, column in FACTOR_COLUMNS.items()), 4)


from simulator_engine import needs_new_factors, eligible_rows, dataset_fingerprint

def _dataset(min_meeting_date: Optional[str], max_meeting_date: Optional[str], model_version: Optional[str], strict: bool=False) -> List[Dict[str, Any]]:
    clauses = ["actual_position IS NOT NULL", "race_number IS NOT NULL"]
    params: List[Any] = []
    if min_meeting_date:
        clauses.append("meeting_date >= %s")
        params.append(min_meeting_date)
    if max_meeting_date:
        clauses.append("meeting_date <= %s")
        params.append(max_meeting_date)
    if model_version:
        clauses.append("model_version = %s")
        params.append(model_version)
    else:
        clauses.append("model_version IN ('2.18.3','2.18.4','2.19.0','2.19.1','2.19.2','2.19.3','2.19.4','2.19.5a','2.19.5b','2.19.6','2.20.0','2.20.0a','2.20.1','2.21.0','2.22.0','2.22.1','2.22.2','2.23.0')")
    if strict:
        clauses.remove("actual_position IS NOT NULL")
        clauses.append("model_version = '2.23.0'")
    clauses.append("meeting_id IS NOT NULL")
    return fetch_all(
        f"""
        SELECT meeting_id, model_version, track, meeting_date, race_id, race_number,
               runner_key, runner_name, tab_number, final_score, confidence,
               market_price, market_rank, actual_position, actual_price,
               last10_score, win_place_score, track_record_score,
               distance_record_score, track_distance_record_score,
               track_condition_score, trainer_score, jockey_score,
               trainer_jockey_score, barrier_score, weight_score, market_score, speed_score,
               class_change_score, form_trend_score, spell_prep_score
        FROM rrt_runner_factor_snapshots
        WHERE {' AND '.join(clauses)}
        ORDER BY meeting_date, meeting_id, race_number, runner_key;
        """,
        tuple(params),
    )


def _race_key(row: Dict[str, Any]) -> Tuple[Any, Any]:
    return row.get("meeting_id"), row.get("race_number")


def _metrics(groups: Dict[Tuple[Any, Any], List[Dict[str, Any]]], score_key: str) -> Dict[str, Any]:
    races = 0
    top1_hits = top4_win_hits = top5_win_hits = top4_place_hits = roughie_hits = 0
    roughie_races = 0
    winner_rank_bands = {"top_4": 0, "rank_5": 0, "ranks_6_8": 0, "ranks_9_12": 0, "ranks_13_20": 0, "outside_top_20": 0}
    selections: List[Dict[str, Any]] = []
    for key, runners in groups.items():
        ranked = sorted(runners, key=lambda r: (_float(r.get(score_key)), -_float(r.get("market_price"))), reverse=True)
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
    replay_name: str = "v2.23.0 production-versus-candidate replay",
    test_weights: Optional[Dict[str, Any]] = None,
    min_meeting_date: Optional[str] = None,
    max_meeting_date: Optional[str] = None,
    model_version: Optional[str] = None,
    roughie_min_price: float = 7.0,
    roughie_min_market_rank: int = 5,
    save_result: bool = True,
    include_selections: bool = False,
) -> Dict[str, Any]:
    try:
        weights = _normalise_weights(test_weights)
        rows = _dataset(min_meeting_date, max_meeting_date, model_version)
        groups: Dict[Tuple[Any, Any], List[Dict[str, Any]]] = {}
        active_row=fetch_one("SELECT weights_json FROM rrt_model_weight_sets WHERE status='Active' ORDER BY activated_at DESC NULLS LAST,created_at DESC LIMIT 1;") or {}
        current_weights = _normalise_weights(active_row.get("weights_json") or DEFAULT_WEIGHTS)
        if test_weights is None:
            weights = current_weights
        strict = needs_new_factors(current_weights, weights)
        if strict:
            rows = eligible_rows(_dataset(min_meeting_date, max_meeting_date, model_version, strict=True))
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
            "dataset": {"fingerprint": dataset_fingerprint(rows), "strict_new_factors": strict, "runner_count": len(rows), "race_count": len(groups), "meeting_count": len({r.get('meeting_id') for r in rows}),
                        "min_meeting_date": min((r.get("meeting_date") for r in rows if r.get("meeting_date") is not None), default=None),
                        "max_meeting_date": max((r.get("meeting_date") for r in rows if r.get("meeting_date") is not None), default=None)},
            "production_weights": current_weights, "candidate_weights": weights,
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
