from typing import Any, Dict, List, Optional
import json
import uuid
import hashlib

from database import fetch_all, fetch_one, execute_sql


SIMULATOR_VERSION = "2.23.0"
MODEL_VERSION = "2.23.0"


CURRENT_MODEL_WEIGHTS = {
    "last10": 14.0,
    "win_place": 8.0,
    "track_record": 7.0,
    "distance_record": 7.0,
    "track_distance": 7.0,
    "track_condition": 7.0,
    "trainer": 6.0,
    "jockey": 6.0,
    "trainer_jockey": 8.0,
    "barrier": 4.0,
    "weight": 2.0,
    "market": 14.0,
    "speed": 10.0,
    "class_change": 0.0, "form_trend": 0.0, "spell_prep": 0.0,
}

ROLLBACK_MODEL_WEIGHTS = {
    "last10": 15.0,
    "win_place": 9.0,
    "track_record": 8.0,
    "distance_record": 8.0,
    "track_distance": 8.0,
    "track_condition": 8.0,
    "trainer": 7.0,
    "jockey": 7.0,
    "trainer_jockey": 9.0,
    "barrier": 4.0,
    "weight": 3.0,
    "market": 14.0,
    "speed": 0.0,
}



DEFAULT_TEST_WEIGHTS = {
    "last10": 14.0,
    "win_place": 8.0,
    "track_record": 7.0,
    "distance_record": 7.0,
    "track_distance": 7.0,
    "track_condition": 7.0,
    "trainer": 6.0,
    "jockey": 6.0,
    "trainer_jockey": 8.0,
    "barrier": 4.0,
    "weight": 2.0,
    "market": 14.0,
    "speed": 10.0,
    "class_change": 0.0, "form_trend": 0.0, "spell_prep": 0.0,
}


DEFAULT_SINGLE_FACTOR_SUITE = [
    {"factor": "class_change", "change": 1.0, "label": "Class Change +1"},
    {"factor": "form_trend", "change": 1.0, "label": "Form Trend +1"},
    {"factor": "spell_prep", "change": 1.0, "label": "Spell Preparation +1"},
    {"factor":"speed","change":3.0,"label":"Speed Rating +3"},
    {"factor":"speed","change":5.0,"label":"Speed Rating +5"},
    {"factor":"speed","change":7.0,"label":"Speed Rating +7"},
    {"factor":"speed","change":10.0,"label":"Speed Rating +10"},
    {"factor": "market", "change": 1.0, "label": "Market +1"},
    {"factor": "market", "change": 2.0, "label": "Market +2"},
    {"factor": "market", "change": 3.0, "label": "Market +3"},
    {"factor": "market", "change": 4.0, "label": "Market +4"},

    {"factor": "win_place", "change": 1.0, "label": "Win / Place +1"},
    {"factor": "win_place", "change": 2.0, "label": "Win / Place +2"},

    {"factor": "last10", "change": 1.0, "label": "Last 10 +1"},
    {"factor": "last10", "change": 2.0, "label": "Last 10 +2"},

    {"factor": "barrier", "change": 1.0, "label": "Barrier +1"},
    {"factor": "barrier", "change": 2.0, "label": "Barrier +2"},

    {"factor": "weight", "change": -1.0, "label": "Weight -1"},
    {"factor": "weight", "change": -2.0, "label": "Weight -2"},

    {"factor": "trainer", "change": -1.0, "label": "Trainer -1"},
    {"factor": "trainer", "change": -2.0, "label": "Trainer -2"},

    {"factor": "trainer_jockey", "change": -1.0, "label": "Trainer / Jockey -1"},
    {"factor": "trainer_jockey", "change": -2.0, "label": "Trainer / Jockey -2"},

    {"factor": "track_condition", "change": -1.0, "label": "Track Condition -1"},
    {"factor": "track_condition", "change": -2.0, "label": "Track Condition -2"},

    {"factor": "distance_record", "change": -1.0, "label": "Distance Record -1"},
    {"factor": "distance_record", "change": -2.0, "label": "Distance Record -2"},

    {"factor": "track_record", "change": -1.0, "label": "Track Record -1"},
    {"factor": "track_record", "change": -2.0, "label": "Track Record -2"},

    {"factor": "track_distance", "change": -1.0, "label": "Track / Distance -1"},
    {"factor": "track_distance", "change": -2.0, "label": "Track / Distance -2"},
]


FACTOR_SCORE_COLUMNS = {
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


def _active_weights() -> Dict[str, float]:
    try:
        row = fetch_one("SELECT weights_json FROM rrt_model_weight_sets WHERE status='Active' ORDER BY activated_at DESC NULLS LAST, created_at DESC LIMIT 1;") or {}
        raw = row.get("weights_json") or {}
        if isinstance(raw, dict) and raw:
            return {key: _to_float(raw.get(key), value) for key, value in CURRENT_MODEL_WEIGHTS.items()}
    except Exception:
        pass
    return dict(CURRENT_MODEL_WEIGHTS)

def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except Exception:
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except Exception:
        return default


def _json_dumps(value: Any) -> str:
    """PostgreSQL JSONB-safe serialiser for dates, datetimes and Decimal-like values."""
    return json.dumps(value, default=str)


def _normalise_weights(weights: Optional[Dict[str, Any]]) -> Dict[str, float]:
    merged = dict(CURRENT_MODEL_WEIGHTS)
    for key, value in (weights or {}).items():
        if key in merged:
            merged[key] = max(0.0, _to_float(value, merged[key]))
    return merged


def _score_runner_from_weights(row: Dict[str, Any], weights: Dict[str, float]) -> float:
    weighted_sum = 0.0
    weight_total = 0.0
    for factor_key, column in FACTOR_SCORE_COLUMNS.items():
        factor_score = _to_float(row.get(column), 50.0)
        factor_weight = _to_float(weights.get(factor_key), 0.0)
        weighted_sum += factor_score * factor_weight
        weight_total += factor_weight
    if weight_total <= 0:
        return 0.0
    return round(weighted_sum / weight_total, 2)



_NEW_FACTORS = ("class_change", "form_trend", "spell_prep")

def needs_new_factors(*weight_sets):
    return any(float(w.get(k) or 0) > 0 for w in weight_sets for k in _NEW_FACTORS)

def dataset_fingerprint(rows):
    columns = ("meeting_id", "race_number", "runner_key", "model_version", "actual_position", "market_price", "market_rank", *FACTOR_SCORE_COLUMNS.values())
    records = sorted(json.dumps([r.get(c) for c in columns], default=str, separators=(",", ":")) for r in rows)
    return hashlib.sha256("\n".join(records).encode()).hexdigest()


def eligible_rows(rows):
    # Conservative: reject the entire captured race, including unresolved runners.
    groups = {}
    for row in rows:
        groups.setdefault((row.get("meeting_id"), row.get("race_number")), []).append(row)
    return [r for group in groups.values()
            if len(group) >= 2
            and len({r.get("runner_key") for r in group}) == len(group)
            and all(r.get("runner_key") is not None and r.get("actual_position") is not None
                    and int(r["actual_position"]) > 0
                    and all(r.get(k + "_score") is not None for k in _NEW_FACTORS) for r in group)
            and any(r["actual_position"] == 1 for r in group)
            for r in group]


def _load_completed_runner_rows(min_meeting_date: Optional[str]=None, max_meeting_date: Optional[str]=None, strict: bool=False) -> List[Dict[str, Any]]:
    where_parts = [
        "actual_position IS NOT NULL",
        "race_number IS NOT NULL",
        "meeting_id IS NOT NULL",
        "model_version IN ('2.18.3','2.18.4','2.19.0','2.19.1','2.19.2','2.19.3','2.19.4','2.19.5a','2.19.5b','2.19.6','2.20.0','2.20.0a','2.20.1','2.21.0','2.22.0','2.22.1','2.22.2','2.23.0')",
    ]
    params: List[Any] = []
    if min_meeting_date:
        where_parts.append("meeting_date >= %s")
        params.append(min_meeting_date)
    if max_meeting_date:
        where_parts.append("meeting_date <= %s")
        params.append(max_meeting_date)
    if strict:
        where_parts.remove("actual_position IS NOT NULL")
        where_parts.append("model_version = '2.23.0'")
    where_sql = " AND ".join(where_parts)
    return fetch_all(f"""
        SELECT meeting_id, model_version, track, meeting_date, race_id, race_number,
               runner_key, runner_name, tab_number, final_score, confidence,
               market_price, market_rank, last10_score, win_place_score,
               track_record_score, distance_record_score, track_distance_record_score,
               track_condition_score, trainer_score, jockey_score, trainer_jockey_score,
               barrier_score, weight_score, market_score, speed_score,
               class_change_score, form_trend_score, spell_prep_score, actual_position, actual_price,
               hit_win, hit_place, factor_json
        FROM rrt_runner_factor_snapshots
        WHERE {where_sql}
        ORDER BY meeting_date ASC, meeting_id ASC, race_number ASC, runner_name ASC;
    """, tuple(params))


def _group_by_race(rows: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(f"{row.get('meeting_id')}|{row.get('race_number')}", []).append(row)
    return grouped


def _category_scores(item: Dict[str, Any]) -> Dict[str, float]:
    final=_to_float(item.get("simulated_score")); wp=_to_float(item.get("win_place_score"),50); last=_to_float(item.get("last10_score"),50)
    speed=_to_float(item.get("speed_score"),50); market=_to_float(item.get("market_score"),50)
    track=(_to_float(item.get("distance_record_score"),50)+_to_float(item.get("track_condition_score"),50))/2
    price=_to_float(item.get("market_price")); value=75 if 7<=price<=20 else 65 if 20<price<=40 else 50 if price>40 else 35
    return {"win_score":final,"each_way_score":round(final*.25+wp*.25+last*.18+speed*.12+track*.10+market*.10,2),
            "value_index":round(final*.28+last*.18+speed*.16+wp*.14+_to_float(item.get("track_record_score"),50)*.09+value*.15,2)}


def _evaluate_race_rows(race_rows: List[Dict[str, Any]], weights: Dict[str, float], roughie_min_price: float=0.0, roughie_min_market_rank: int=0, roughie_min_score: float=0.0) -> Dict[str, Any]:
    scored=[]
    for row in race_rows:
        item={**row,"simulated_score":_score_runner_from_weights(row,weights)}; item.update(_category_scores(item)); scored.append(item)
    win_ranked=sorted(scored,key=lambda x:(_to_float(x.get("win_score")),-_to_float(x.get("market_price"),9999)),reverse=True)
    top_win=win_ranked[:4]; win_keys={x.get("runner_key") for x in top_win}
    ew_ranked=sorted(scored,key=lambda x:_to_float(x.get("each_way_score")),reverse=True)
    each_way=[x for x in ew_ranked if x.get("runner_key") not in win_keys][:2]
    for x in ew_ranked:
        if len(each_way)>=4: break
        if x.get("runner_key") in {y.get("runner_key") for y in each_way}: continue
        if x.get("runner_key") in win_keys and sum(1 for y in each_way if y.get("runner_key") in win_keys)>=2: continue
        each_way.append(x)
    # v2.20.0: one Top 20 ranking feeds all categories. Roughies are selected
    # from ranks 5-20 using the dedicated roughie/value profile, without hard odds thresholds.
    top_20 = win_ranked[:20]
    roughie_pool = top_20[4:20]
    roughies = sorted(roughie_pool, key=lambda x:_to_float(x.get("value_index")), reverse=True)[:4]
    return {"top_20":top_20,"top_4_win":top_win,"top_4_each_way":each_way,"top_4_roughies":roughies}


def _selection_summary(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "meeting_id": item.get("meeting_id"),
        "track": item.get("track"),
        "meeting_date": item.get("meeting_date"),
        "race_number": item.get("race_number"),
        "runner": item.get("runner_name"),
        "tab_number": item.get("tab_number"),
        "market_price": item.get("market_price"),
        "market_rank": item.get("market_rank"),
        "simulated_score": item.get("simulated_score"),
        "actual_position": item.get("actual_position"),
        "hit_win": item.get("actual_position") == 1,
        "hit_place": item.get("actual_position") in [1, 2, 3],
        "hit_roughie_place": item.get("actual_position") in [1, 2, 3],
    }


def _evaluate_grouped_races(grouped: Dict[str, List[Dict[str, Any]]], weights: Dict[str, float], roughie_min_price: float, roughie_min_market_rank: int, roughie_min_score: float) -> Dict[str, Any]:
    race_results = []
    race_count = len(grouped)
    top_win_hits = 0
    top1_win_hits = 0
    each_way_hits = 0
    each_way_total = 0
    roughie_hits = 0
    roughie_total = 0
    winner_rank_bands = {"top_4": 0, "rank_5": 0, "ranks_6_8": 0, "ranks_9_12": 0, "ranks_13_20": 0, "outside_top_20": 0}
    for race_key, race_rows in grouped.items():
        evaluated = _evaluate_race_rows(race_rows, weights, roughie_min_price, roughie_min_market_rank, roughie_min_score)
        top1_hit = bool(evaluated["top_4_win"]) and evaluated["top_4_win"][0].get("actual_position") == 1
        win_hit = any(item.get("actual_position") == 1 for item in evaluated["top_4_win"])
        ew_hits = sum(1 for item in evaluated["top_4_each_way"] if item.get("actual_position") in [1,2,3])
        rough_hits = sum(1 for item in evaluated["top_4_roughies"] if item.get("actual_position") in [1,2,3])
        winner = next((item for item in evaluated["top_20"] if _to_int(item.get("actual_position"), 999) == 1), None)
        if winner is not None:
            winner_rank = next((idx + 1 for idx, item in enumerate(evaluated["top_20"]) if _runner_identity(item) == _runner_identity(winner)), 999)
            if winner_rank <= 4: winner_rank_bands["top_4"] += 1
            elif winner_rank == 5: winner_rank_bands["rank_5"] += 1
            elif winner_rank <= 8: winner_rank_bands["ranks_6_8"] += 1
            elif winner_rank <= 12: winner_rank_bands["ranks_9_12"] += 1
            elif winner_rank <= 20: winner_rank_bands["ranks_13_20"] += 1
            else: winner_rank_bands["outside_top_20"] += 1
        top1_win_hits += 1 if top1_hit else 0
        top_win_hits += 1 if win_hit else 0
        each_way_hits += ew_hits
        each_way_total += len(evaluated["top_4_each_way"])
        roughie_hits += rough_hits
        roughie_total += len(evaluated["top_4_roughies"])
        first = race_rows[0] if race_rows else {}
        race_results.append({
            "race_key": race_key,
            "meeting_id": first.get("meeting_id"),
            "track": first.get("track"),
            "meeting_date": first.get("meeting_date"),
            "race_number": first.get("race_number"),
            "runner_count": len(race_rows),
            "top_win_hit": win_hit,
            "each_way_hit_count": ew_hits,
            "roughie_hit_count": rough_hits,
            "top_4_win": [_selection_summary(i) for i in evaluated["top_4_win"]],
            "top_4_each_way": [_selection_summary(i) for i in evaluated["top_4_each_way"]],
            "top_4_roughies": [_selection_summary(i) for i in evaluated["top_4_roughies"]],
        })
    top1_rate = round((top1_win_hits / race_count) * 100, 2) if race_count else 0.0
    top_win_rate = round((top_win_hits / race_count) * 100, 2) if race_count else 0.0
    each_way_rate = round((each_way_hits / each_way_total) * 100, 2) if each_way_total else 0.0
    roughie_rate = round((roughie_hits / roughie_total) * 100, 2) if roughie_total else 0.0
    overall = round((top_win_rate * 0.45) + (each_way_rate * 0.35) + (roughie_rate * 0.20), 2)
    return {
        "race_count": race_count,
        "selection_totals": {"top1_win_total": race_count, "top1_win_hits": top1_win_hits, "top4_win_total": race_count, "top4_win_hits": top_win_hits, "each_way_total": each_way_total, "each_way_hits": each_way_hits, "roughie_total": roughie_total, "roughie_hits": roughie_hits},
        "metrics": {"top5_winner_coverage_rate": round(100 * (winner_rank_bands["top_4"] + winner_rank_bands["rank_5"]) / race_count, 2) if race_count else 0.0, "top1_win_strike_rate": top1_rate, "top4_winner_coverage_rate": top_win_rate, "each_way_strike_rate": each_way_rate, "roughie_strike_rate": roughie_rate, "overall_accuracy": overall},
        "winner_rank_bands": {k: {"count": v, "rate": round((v / race_count) * 100, 2) if race_count else 0.0} for k, v in winner_rank_bands.items()},
        "race_results_preview": race_results[:25],
    }


def _simulation_recommendation(improvement: Dict[str, Any]) -> Dict[str, Any]:
    overall = _to_float(improvement.get("overall_accuracy"))
    top_win = _to_float(improvement.get("top_win_strike_rate"))
    each_way = _to_float(improvement.get("each_way_strike_rate"))
    roughie = _to_float(improvement.get("roughie_strike_rate"))
    if overall >= 2 and top_win >= 0 and each_way >= 0:
        return {"status": "Promising", "priority": "High", "message": "Simulation improved overall accuracy without weakening top-win or each-way performance."}
    if overall > 0 and roughie > 0:
        return {"status": "Monitor", "priority": "Medium", "message": "Simulation improved roughie performance and total accuracy, but requires more testing before production review."}
    if overall < -1:
        return {"status": "Reject", "priority": "High", "message": "Simulation reduced overall accuracy and should not be promoted."}
    return {"status": "Neutral", "priority": "Medium", "message": "Simulation did not materially outperform the current model."}


def _runner_identity(item: Dict[str, Any]) -> str:
    return f"{item.get('meeting_id')}|{item.get('race_number')}|{item.get('runner_key') or item.get('runner_name') or item.get('tab_number')}"


def _calculate_sensitivity_metrics(
    grouped: Dict[str, List[Dict[str, Any]]],
    current_weights: Dict[str, float],
    proposed_weights: Dict[str, float],
) -> Dict[str, Any]:
    runner_count = 0
    runners_score_changed = 0
    total_abs_score_movement = 0.0
    max_score_movement = 0.0

    race_count = 0
    races_with_top4_changed = 0
    races_with_order_changed = 0
    top4_entries_added = 0
    top4_entries_removed = 0
    winner_promoted_into_top4 = 0
    winner_demoted_from_top4 = 0

    for race_key, race_rows in grouped.items():
        race_count += 1

        current_ranked = []
        proposed_ranked = []

        for row in race_rows:
            runner_count += 1
            current_score = _score_runner_from_weights(row, current_weights)
            proposed_score = _score_runner_from_weights(row, proposed_weights)

            movement = round(proposed_score - current_score, 4)
            abs_movement = abs(movement)

            if abs_movement >= 0.0001:
                runners_score_changed += 1

            total_abs_score_movement += abs_movement
            max_score_movement = max(max_score_movement, abs_movement)

            current_ranked.append({**row, "simulated_score": current_score})
            proposed_ranked.append({**row, "simulated_score": proposed_score})

        current_ranked = sorted(
            current_ranked,
            key=lambda item: (
                _to_float(item.get("simulated_score")),
                -_to_float(item.get("market_price"), 9999),
            ),
            reverse=True,
        )
        proposed_ranked = sorted(
            proposed_ranked,
            key=lambda item: (
                _to_float(item.get("simulated_score")),
                -_to_float(item.get("market_price"), 9999),
            ),
            reverse=True,
        )

        current_top4 = current_ranked[:4]
        proposed_top4 = proposed_ranked[:4]

        current_top4_ids = [_runner_identity(item) for item in current_top4]
        proposed_top4_ids = [_runner_identity(item) for item in proposed_top4]

        current_top4_set = set(current_top4_ids)
        proposed_top4_set = set(proposed_top4_ids)

        added = proposed_top4_set - current_top4_set
        removed = current_top4_set - proposed_top4_set

        if added or removed:
            races_with_top4_changed += 1

        if current_top4_ids != proposed_top4_ids:
            races_with_order_changed += 1

        top4_entries_added += len(added)
        top4_entries_removed += len(removed)

        current_winner_ids = {
            _runner_identity(item)
            for item in current_ranked
            if _to_int(item.get("actual_position")) == 1
        }

        if current_winner_ids:
            winner_id = list(current_winner_ids)[0]
            if winner_id in added:
                winner_promoted_into_top4 += 1
            if winner_id in removed:
                winner_demoted_from_top4 += 1

    avg_score_movement = (
        round(total_abs_score_movement / runner_count, 4)
        if runner_count
        else 0.0
    )

    stability_index = (
        round(((race_count - races_with_top4_changed) / race_count) * 100, 2)
        if race_count
        else 100.0
    )

    return {
        "runner_count": runner_count,
        "runners_score_changed": runners_score_changed,
        "score_change_rate": round((runners_score_changed / runner_count) * 100, 2) if runner_count else 0.0,
        "average_abs_score_movement": avg_score_movement,
        "max_abs_score_movement": round(max_score_movement, 4),
        "race_count": race_count,
        "races_with_top4_changed": races_with_top4_changed,
        "races_with_order_changed": races_with_order_changed,
        "top4_entries_added": top4_entries_added,
        "top4_entries_removed": top4_entries_removed,
        "winner_promoted_into_top4": winner_promoted_into_top4,
        "winner_demoted_from_top4": winner_demoted_from_top4,
        "prediction_stability_index": stability_index,
        "interpretation": _sensitivity_interpretation(
            stability_index=stability_index,
            avg_score_movement=avg_score_movement,
            top4_changes=races_with_top4_changed,
            winner_promoted=winner_promoted_into_top4,
            winner_demoted=winner_demoted_from_top4,
        ),
    }


def _sensitivity_interpretation(
    stability_index: float,
    avg_score_movement: float,
    top4_changes: int,
    winner_promoted: int,
    winner_demoted: int,
) -> str:
    if top4_changes == 0:
        return "Weights moved scores but did not change Top 4 selections."

    if winner_promoted > winner_demoted:
        return "Simulation promoted more winners into Top 4 than it removed."

    if winner_demoted > winner_promoted:
        return "Simulation removed more winners from Top 4 than it promoted."

    if stability_index >= 95:
        return "High stability: limited ranking movement."

    if avg_score_movement < 0.5:
        return "Low sensitivity: score movement is too small to materially change selections."

    return "Moderate sensitivity: rankings changed but outcome improvement was not proven."

def run_weight_simulation(test_weights: Optional[Dict[str, Any]]=None, simulation_name: str="v2.23.0 analysis-only simulation", notes: str="", min_meeting_date: Optional[str]=None, max_meeting_date: Optional[str]=None, roughie_min_price: float=7.0, roughie_min_market_rank: int=5, roughie_min_score: float=50.0, save_result: bool=True,
    simulation_group: str = "manual",
    factor_tested: Optional[str] = None,
    old_weight: Optional[float] = None,
    new_weight: Optional[float] = None,
    change_amount: Optional[float] = None,
    _preloaded_rows: Optional[List[Dict[str, Any]]] = None,
    _preloaded_grouped: Optional[Dict[str, List[Dict[str, Any]]]] = None) -> Dict[str, Any]:
    try:
        rows = _preloaded_rows if _preloaded_rows is not None else _load_completed_runner_rows(min_meeting_date, max_meeting_date)
        grouped = _preloaded_grouped if _preloaded_grouped is not None else _group_by_race(rows)
        current_weights = _normalise_weights(_active_weights())
        proposed_weights = _normalise_weights(test_weights or current_weights)
        strict = needs_new_factors(current_weights, proposed_weights)
        if strict:
            rows = eligible_rows(_load_completed_runner_rows(min_meeting_date, max_meeting_date, strict=True))
            grouped = _group_by_race(rows)
        if not grouped:
            return {"success": False, "error": "No eligible completed races", "dataset": {"completed_runner_rows": 0, "race_count": 0, "strict_new_factors": strict}}
        current_result = _evaluate_grouped_races(grouped, current_weights, 0.0, 0, 0.0)
        simulated_result = _evaluate_grouped_races(grouped, proposed_weights, 0.0, 0, 0.0)
        cm = current_result.get("metrics") or {}
        sm = simulated_result.get("metrics") or {}
        improvement = {k: round(_to_float(sm.get(k)) - _to_float(cm.get(k)), 2) for k in ["top1_win_strike_rate", "top4_winner_coverage_rate", "top5_winner_coverage_rate", "each_way_strike_rate", "roughie_strike_rate", "overall_accuracy"]}
        simulation_id = str(uuid.uuid4())
        response = {
            "success": True,
            "provider": "RRT Predictor",
            "simulator_version": SIMULATOR_VERSION,
            "report": "historical_weight_simulation",
            "simulation_id": simulation_id,
            "simulation_name": simulation_name,
            "simulation_group": simulation_group,
            "factor_tested": factor_tested,
            "old_weight": old_weight,
            "new_weight": new_weight,
            "change_amount": change_amount,
            "analysis_only": True,
            "prediction_model_changed": False,
            "dataset": {"fingerprint": dataset_fingerprint(rows), "strict_new_factors": strict, "completed_runner_rows": len(rows), "race_count": len(grouped), "min_meeting_date": min_meeting_date, "max_meeting_date": max_meeting_date},
            "roughie_rules": {"method": "value_ranked_from_meeting_ranks_5_to_20", "thresholds_applied": False, "top_20_framework": True},
            "current_weights": current_weights,
            "test_weights": proposed_weights,
            "current_model": current_result,
            "simulated_model": simulated_result,
            "improvement": improvement,
            "sensitivity": _calculate_sensitivity_metrics(
                grouped=grouped,
                current_weights=current_weights,
                proposed_weights=proposed_weights,
            ),
            "recommendation": _simulation_recommendation(improvement),
            "notes": notes,
            "safety_note": "Calibration evidence only. The baseline is loaded from the active PostgreSQL production weight set; this endpoint does not change it.",
        }
        if save_result:
            response["postgres_history"] = save_weight_simulation(response)
        return response
    except Exception as error:
        return {"success": False, "provider": "RRT Predictor", "simulator_version": SIMULATOR_VERSION, "report": "historical_weight_simulation", "error": str(error)}


def save_weight_simulation(simulation: Dict[str, Any]) -> Dict[str, Any]:
    try:
        execute_sql("""
            INSERT INTO rrt_weight_simulations (
                simulation_id, simulation_name, simulator_version, model_version, dataset_runner_count, dataset_race_count,
                current_weights_json, test_weights_json, roughie_rules_json, current_metrics_json, simulated_metrics_json,
                improvement_json, recommendation_json, simulation_json, notes,
                simulation_group, factor_tested, old_weight, new_weight, change_amount
            ) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (simulation_id) DO UPDATE SET
                simulation_name=EXCLUDED.simulation_name, test_weights_json=EXCLUDED.test_weights_json,
                roughie_rules_json=EXCLUDED.roughie_rules_json, current_metrics_json=EXCLUDED.current_metrics_json,
                simulated_metrics_json=EXCLUDED.simulated_metrics_json, improvement_json=EXCLUDED.improvement_json,
                recommendation_json=EXCLUDED.recommendation_json, simulation_json=EXCLUDED.simulation_json,
                notes=EXCLUDED.notes, simulation_group=EXCLUDED.simulation_group,
                factor_tested=EXCLUDED.factor_tested, old_weight=EXCLUDED.old_weight,
                new_weight=EXCLUDED.new_weight, change_amount=EXCLUDED.change_amount,
                created_at=NOW();
        """, (
            simulation.get("simulation_id"), simulation.get("simulation_name"), simulation.get("simulator_version"), MODEL_VERSION,
            (simulation.get("dataset") or {}).get("completed_runner_rows"), (simulation.get("dataset") or {}).get("race_count"),
            _json_dumps(simulation.get("current_weights") or {}), _json_dumps(simulation.get("test_weights") or {}), _json_dumps(simulation.get("roughie_rules") or {}),
            _json_dumps((simulation.get("current_model") or {}).get("metrics") or {}), _json_dumps((simulation.get("simulated_model") or {}).get("metrics") or {}),
            _json_dumps(simulation.get("improvement") or {}), _json_dumps(simulation.get("recommendation") or {}), _json_dumps(simulation), simulation.get("notes") or "",
            simulation.get("simulation_group"), simulation.get("factor_tested"), simulation.get("old_weight"),
            simulation.get("new_weight"), simulation.get("change_amount"),
        ))
        return {"success": True, "provider": "PostgreSQL", "message": "Weight simulation saved.", "simulation_id": simulation.get("simulation_id"), "duplicate_safe": True}
    except Exception as error:
        return {"success": False, "provider": "PostgreSQL", "message": "Failed to save weight simulation.", "error": str(error)}


def get_simulation_history(limit: int=20) -> Dict[str, Any]:
    try:
        rows = fetch_all("""
            SELECT simulation_id, simulation_name, simulator_version, model_version, dataset_runner_count, dataset_race_count,
                   current_metrics_json, simulated_metrics_json, improvement_json, recommendation_json, notes,
                   simulation_group, factor_tested, old_weight, new_weight, change_amount, created_at
            FROM rrt_weight_simulations ORDER BY created_at DESC LIMIT %s;
        """, (limit,))
        return {"success": True, "provider": "PostgreSQL", "simulator_version": SIMULATOR_VERSION, "report": "simulation_history", "limit": limit, "simulation_count": len(rows), "simulations": rows}
    except Exception as error:
        return {"success": False, "provider": "PostgreSQL", "simulator_version": SIMULATOR_VERSION, "report": "simulation_history", "error": str(error)}


def get_best_simulations(limit: int=10) -> Dict[str, Any]:
    try:
        rows = fetch_all("""
            SELECT simulation_id, simulation_name, simulator_version, model_version, dataset_runner_count, dataset_race_count,
                   ROUND((improvement_json->>'overall_accuracy')::NUMERIC, 2) AS overall_improvement,
                   ROUND((improvement_json->>'top4_winner_coverage_rate')::NUMERIC, 2) AS top_win_improvement,
                   ROUND((improvement_json->>'each_way_strike_rate')::NUMERIC, 2) AS each_way_improvement,
                   ROUND((improvement_json->>'roughie_strike_rate')::NUMERIC, 2) AS roughie_improvement,
                   recommendation_json, notes, created_at
            FROM rrt_weight_simulations
            ORDER BY overall_improvement DESC, roughie_improvement DESC LIMIT %s;
        """, (limit,))
        return {"success": True, "provider": "PostgreSQL", "simulator_version": SIMULATOR_VERSION, "report": "best_simulations", "limit": limit, "simulation_count": len(rows), "simulations": rows}
    except Exception as error:
        return {"success": False, "provider": "PostgreSQL", "simulator_version": SIMULATOR_VERSION, "report": "best_simulations", "error": str(error)}



def run_default_simulation_suite(
    min_meeting_date: Optional[str] = None,
    max_meeting_date: Optional[str] = None,
    roughie_min_price: float = 10.0,
    roughie_min_market_rank: int = 6,
    roughie_min_score: float = 45.0,
) -> Dict[str, Any]:
    """Run one-factor-at-a-time simulations and save each result."""
    try:
        results: List[Dict[str, Any]] = []
        rows = _load_completed_runner_rows(min_meeting_date, max_meeting_date)
        grouped = _group_by_race(rows)
        active_weights = _normalise_weights(_active_weights())

        for test in DEFAULT_SINGLE_FACTOR_SUITE:
            factor = test.get("factor")
            change = _to_float(test.get("change"))
            old_weight = _to_float(active_weights.get(factor))
            new_weight = max(0.0, old_weight + change)

            test_weights = dict(active_weights)
            test_weights[factor] = new_weight
            label = test.get("label") or f"{factor} {change:+.0f}"

            result = run_weight_simulation(
                test_weights=test_weights,
                simulation_name=str(label),
                notes="v2.23.0 active-baseline Top 20 Value Index suite",
                min_meeting_date=min_meeting_date,
                max_meeting_date=max_meeting_date,
                roughie_min_price=roughie_min_price,
                roughie_min_market_rank=roughie_min_market_rank,
                roughie_min_score=roughie_min_score,
                save_result=True,
                simulation_group="v2.23.0 active-baseline Top 20 Value Index suite",
                factor_tested=factor,
                old_weight=old_weight,
                new_weight=new_weight,
                change_amount=round(new_weight - old_weight, 2),
                _preloaded_rows=rows,
                _preloaded_grouped=grouped,
            )

            results.append(
                {
                    "simulation_id": result.get("simulation_id"),
                    "simulation_name": result.get("simulation_name"),
                    "factor_tested": factor,
                    "old_weight": old_weight,
                    "new_weight": new_weight,
                    "change_amount": round(new_weight - old_weight, 2),
                    "success": result.get("success"),
                    "improvement": result.get("improvement"),
                    "recommendation": result.get("recommendation"),
                    "sensitivity": result.get("sensitivity"),
                    "postgres_history": result.get("postgres_history"),
                }
            )

        improved = [
            item for item in results
            if _to_float((item.get("improvement") or {}).get("overall_accuracy")) > 0
        ]
        rejected = [
            item for item in results
            if (item.get("recommendation") or {}).get("status") == "Reject"
        ]
        neutral = [
            item for item in results
            if item not in improved and item not in rejected
        ]

        ranked = sorted(
            results,
            key=lambda item: _to_float((item.get("improvement") or {}).get("overall_accuracy")),
            reverse=True,
        )

        return {
            "success": True,
            "provider": "RRT Predictor",
            "simulator_version": SIMULATOR_VERSION,
            "report": "default_single_factor_simulation_suite",
            "analysis_only": True,
            "prediction_model_changed": False,
            "simulation_count": len(results),
            "rank_band_framework": ["top_4", "rank_5", "ranks_6_8", "ranks_9_12", "ranks_13_20", "outside_top_20"],
            "memory_bounded": True,
            "dataset_loaded_once": True,
            "roughie_selection_method": "value_ranked_from_meeting_ranks_5_to_20",
            "summary": {
                "improved": len(improved),
                "neutral": len(neutral),
                "rejected": len(rejected),
                "best_simulation": ranked[0] if ranked else None,
                "recommended_for_further_testing": ranked[:5],
            },
            "results": ranked,
            "safety_note": "Simulation suite only. No production model weights have been changed.",
        }

    except Exception as error:
        return {
            "success": False,
            "provider": "RRT Predictor",
            "simulator_version": SIMULATOR_VERSION,
            "report": "default_single_factor_simulation_suite",
            "error": str(error),
        }


def run_production_calibration(
    min_meeting_date: Optional[str] = None,
    max_meeting_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the retained production-calibration comparison under v2.23.0 metadata."""
    return run_weight_simulation(
        test_weights=CURRENT_MODEL_WEIGHTS,
        simulation_name="v2.23.0 production calibration",
        notes="Rollback baseline versus active calibrated production weights on completed native full-field rows.",
        min_meeting_date=min_meeting_date,
        max_meeting_date=max_meeting_date,
        roughie_min_price=7.0,
        roughie_min_market_rank=5,
        roughie_min_score=50.0,
        save_result=True,
        simulation_group="v2.23.0 production calibration",
    )


def get_active_weight_summary() -> Dict[str, Any]:
    active_weights = _active_weights()
    return {
        "success": True,
        "simulator_version": SIMULATOR_VERSION,
        "model_version": MODEL_VERSION,
        "active_weights": active_weights,
        "rollback_weights": ROLLBACK_MODEL_WEIGHTS,
        "active_weight_total": round(sum(active_weights.values()), 2),
        "rollback_weight_total": round(sum(ROLLBACK_MODEL_WEIGHTS.values()), 2),
        "automatic_weight_changes_enabled": False,
    }


def get_simulation_report(simulation_id: Optional[str]=None) -> Dict[str, Any]:
    try:
        if simulation_id:
            row = fetch_one("SELECT simulation_json FROM rrt_weight_simulations WHERE simulation_id = %s LIMIT 1;", (simulation_id,))
        else:
            row = fetch_one("SELECT simulation_json FROM rrt_weight_simulations ORDER BY created_at DESC LIMIT 1;")
        if not row:
            return {"success": False, "provider": "PostgreSQL", "simulator_version": SIMULATOR_VERSION, "message": "No simulation report found.", "simulation_id": simulation_id}
        simulation_json = row.get("simulation_json") or {}
        if isinstance(simulation_json, str):
            simulation_json = json.loads(simulation_json)
        return {"success": True, "provider": "PostgreSQL", "simulator_version": SIMULATOR_VERSION, "report": "simulation_report", "simulation": simulation_json}
    except Exception as error:
        return {"success": False, "provider": "PostgreSQL", "simulator_version": SIMULATOR_VERSION, "report": "simulation_report", "error": str(error)}


def run_no_market_comparison(min_meeting_date: Optional[str]=None, max_meeting_date: Optional[str]=None) -> Dict[str, Any]:
    """v2.23.0 analysis-only comparison: remove Market and normalise remaining active weights."""
    active = _active_weights()
    no_market = dict(active)
    no_market["market"] = 0.0
    remaining = sum(max(0.0, _to_float(v)) for v in no_market.values())
    if remaining <= 0:
        return {"success":False,"analysis_version":"2.23.0","error":"No positive non-market weight available."}
    normalised = {k: round((max(0.0,_to_float(v))/remaining)*100.0,6) for k,v in no_market.items()}
    result = run_weight_simulation(
        test_weights=normalised,
        simulation_name="v2.23.0 No-Market historical comparison",
        notes="Analysis only: Market removed; all remaining active production weights proportionally normalised. Production is unchanged.",
        min_meeting_date=min_meeting_date,
        max_meeting_date=max_meeting_date,
        save_result=True,
        simulation_group="v2.23.0 no-market-analysis",
    )
    if isinstance(result, dict):
        result.update({"analysis_version":"2.23.0","analysis":"no_market_comparison","analysis_only":True,"market_removed":True,"production_weights_changed":False,"normalised_no_market_weights":normalised,"saved_for_reporting":True})
    return result
