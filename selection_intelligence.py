from typing import Any, Dict, List, Optional
import json
from datetime import datetime

from database import fetch_all, fetch_one, execute_sql


SELECTION_INTELLIGENCE_VERSION = "2.23.1"
MODEL_VERSION = "2.23.1"


FACTOR_COLUMNS = [
    ("last10_score", "Last 10 Form"),
    ("win_place_score", "Win / Place Record"),
    ("track_record_score", "Track Record"),
    ("distance_record_score", "Distance Record"),
    ("track_distance_record_score", "Track / Distance Record"),
    ("track_condition_score", "Track Condition"),
    ("trainer_score", "Trainer"),
    ("jockey_score", "Jockey"),
    ("trainer_jockey_score", "Trainer / Jockey"),
    ("barrier_score", "Barrier"),
    ("weight_score", "Weight Carried"),
    ("market_score", "Market"),
    ("speed_score", "Normalised Speed Rating"),
    ("class_change_score", "Class Change"),
    ("form_trend_score", "Form Trend"),
    ("spell_prep_score", "Spell / First-Up / Second-Up"),
]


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
    return json.dumps(value, default=str)


def _load_completed_rows(
    min_meeting_date: Optional[str] = None,
    max_meeting_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    where_parts = [
        "actual_position IS NOT NULL",
        "meeting_id IS NOT NULL",
        "race_number IS NOT NULL",
        "model_version IN ('2.18.3','2.18.4','2.19.0','2.19.1','2.19.2','2.19.3','2.19.4','2.19.5a','2.19.5b','2.19.6','2.20.0','2.20.0a','2.20.1','2.21.0','2.22.0','2.22.1','2.22.2','2.23.0','2.23.1')",
    ]
    params: List[Any] = []

    if min_meeting_date:
        where_parts.append("meeting_date >= %s")
        params.append(min_meeting_date)

    if max_meeting_date:
        where_parts.append("meeting_date <= %s")
        params.append(max_meeting_date)

    return fetch_all(
        f"""
        WITH candidates AS (SELECT *, DENSE_RANK() OVER (PARTITION BY meeting_id,race_number ORDER BY model_version DESC) AS version_rank FROM rrt_runner_factor_snapshots WHERE {" AND ".join(where_parts)})
        SELECT
            meeting_id, model_version, track, meeting_date, race_id, race_number,
            runner_key, runner_name, tab_number, final_score, confidence,
            market_price, market_rank, last10_score, win_place_score,
            track_record_score, distance_record_score, track_distance_record_score,
            track_condition_score, trainer_score, jockey_score, trainer_jockey_score,
            barrier_score, weight_score, market_score, speed_score, class_change_score, form_trend_score, spell_prep_score, actual_position, actual_price,
            hit_win, hit_place
        FROM candidates
        WHERE version_rank=1
        ORDER BY meeting_date ASC, meeting_id ASC, race_number ASC, final_score DESC, runner_name ASC;
        """,
        tuple(params),
    )


def _load_selection_depth_summary(
    min_meeting_date: Optional[str] = None,
    max_meeting_date: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Lightweight PostgreSQL aggregation for Top 1-5 winner coverage.

    It mirrors the production ranking order used by _rank_race while avoiding
    a full Python materialisation simply to calculate selection-depth metrics.
    """
    where_parts = [
        "actual_position IS NOT NULL",
        "meeting_id IS NOT NULL",
        "race_number IS NOT NULL",
        "model_version IN ('2.18.3','2.18.4','2.19.0','2.19.1','2.19.2','2.19.3','2.19.4','2.19.5a','2.19.5b','2.19.6','2.20.0','2.20.0a','2.20.1','2.21.0','2.22.0','2.22.1','2.22.2','2.23.0','2.23.1')",
    ]
    params: List[Any] = []

    if min_meeting_date:
        where_parts.append("meeting_date >= %s")
        params.append(min_meeting_date)

    if max_meeting_date:
        where_parts.append("meeting_date <= %s")
        params.append(max_meeting_date)

    row = fetch_one(
        f"""
        WITH candidates AS (SELECT *, DENSE_RANK() OVER (PARTITION BY meeting_id,race_number ORDER BY model_version DESC) AS version_rank FROM rrt_runner_factor_snapshots WHERE {" AND ".join(where_parts)}),
        ranked AS (
            SELECT
                meeting_id,
                race_number,
                meeting_date,
                runner_name,
                actual_position,
                COUNT(*) OVER (
                    PARTITION BY meeting_id, race_number
                ) AS runner_count,
                ROW_NUMBER() OVER (
                    PARTITION BY meeting_id, race_number
                    ORDER BY
                        final_score DESC NULLS LAST,
                        confidence DESC NULLS LAST,
                        market_price ASC NULLS LAST,
                        runner_name ASC
                ) AS rrt_rank
            FROM candidates
            WHERE version_rank=1
        ),
        race_winners AS (
            SELECT
                meeting_id,
                race_number,
                MAX(meeting_date) AS meeting_date,
                MAX(runner_count) AS runner_count,
                MIN(rrt_rank) FILTER (WHERE actual_position = 1) AS winner_rank
            FROM ranked
            GROUP BY meeting_id, race_number
        ),
        eligible AS (
            SELECT *
            FROM race_winners
            WHERE runner_count >= 4
              AND winner_rank IS NOT NULL
        )
        SELECT
            (SELECT COUNT(*) FROM ranked) AS runner_rows,
            (SELECT COUNT(*) FROM race_winners) AS all_completed_races,
            COUNT(*) AS race_count,
            MIN(meeting_date) AS min_meeting_date,
            MAX(meeting_date) AS max_meeting_date,
            COUNT(*) FILTER (WHERE winner_rank <= 1) AS top1_hit_count,
            COUNT(*) FILTER (WHERE winner_rank <= 2) AS top2_hit_count,
            COUNT(*) FILTER (WHERE winner_rank <= 3) AS top3_hit_count,
            COUNT(*) FILTER (WHERE winner_rank <= 4) AS top4_hit_count,
            COUNT(*) FILTER (WHERE winner_rank <= 5) AS top5_hit_count,
            COUNT(*) FILTER (WHERE winner_rank = 4) AS rank4_incremental_winners,
            COUNT(*) FILTER (WHERE winner_rank = 5) AS rank5_incremental_winners
        FROM eligible;
        """,
        tuple(params),
    ) or {}

    race_count = _to_int(row.get("race_count"))
    top1 = _to_int(row.get("top1_hit_count"))
    top2 = _to_int(row.get("top2_hit_count"))
    top3 = _to_int(row.get("top3_hit_count"))
    top4 = _to_int(row.get("top4_hit_count"))
    top5 = _to_int(row.get("top5_hit_count"))
    rank4 = _to_int(row.get("rank4_incremental_winners"))
    rank5 = _to_int(row.get("rank5_incremental_winners"))
    all_completed_races = _to_int(row.get("all_completed_races"))

    def pct(value: int) -> float:
        return round((value / race_count) * 100, 2) if race_count else 0.0

    return {
        "runner_rows": _to_int(row.get("runner_rows")),
        "race_count": race_count,
        "all_completed_races": all_completed_races,
        "excluded_partial_races": max(all_completed_races - race_count, 0),
        "min_meeting_date": row.get("min_meeting_date"),
        "max_meeting_date": row.get("max_meeting_date"),
        "top1_hit_count": top1,
        "top1_hit_rate": pct(top1),
        "top2_hit_count": top2,
        "top2_hit_rate": pct(top2),
        "top3_hit_count": top3,
        "top3_hit_rate": pct(top3),
        "top4_hit_count": top4,
        "top4_hit_rate": pct(top4),
        "top5_hit_count": top5,
        "top5_hit_rate": pct(top5),
        "rank4_incremental_winners": rank4,
        "rank5_incremental_winners": rank5,
        "top4_incremental_gain_vs_top3": pct(top4 - top3),
        "top5_incremental_gain_vs_top4": pct(top5 - top4),
        "top5_incremental_gain_vs_top3": pct(top5 - top3),
        "ranks4_5_incremental_winners": top5 - top3,
    }


def _group_by_race(rows: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(f"{row.get('meeting_id')}|{row.get('race_number')}", []).append(row)
    return grouped


def _rank_race(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    # Sort the existing row dictionaries in-place and attach the rank.
    # Avoid cloning every runner row; the full-field dataset is large enough
    # that repeated dictionary copies can push a 512 MB Render instance over
    # its memory ceiling during a full historical analysis.
    ranked = sorted(
        rows,
        key=lambda item: (
            _to_float(item.get("final_score")),
            _to_float(item.get("confidence")),
            -_to_float(item.get("market_price"), 9999),
        ),
        reverse=True,
    )
    for index, row in enumerate(ranked, start=1):
        row["rrt_rank"] = index
    return ranked


def _factor_gap_summary(winner: Dict[str, Any], top4: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not winner or not top4:
        return []

    avg_top4: Dict[str, float] = {}
    for column, label in FACTOR_COLUMNS:
        if winner.get(column) is None or any(item.get(column) is None for item in top4):
            continue
        avg_top4[column] = round(sum(_to_float(item.get(column), 50.0) for item in top4) / max(len(top4), 1), 2)

    gaps = []
    for column, label in FACTOR_COLUMNS:
        if column not in avg_top4:
            continue
        winner_score = round(_to_float(winner.get(column), 50.0), 2)
        top4_average = avg_top4.get(column, 50.0)
        gap = round(winner_score - top4_average, 2)
        gaps.append({
            "factor": column.replace("_score", ""),
            "label": label,
            "winner_score": winner_score,
            "top4_average": top4_average,
            "gap": gap,
            "interpretation": "Winner stronger than selected group" if gap >= 5 else "Winner weaker than selected group" if gap <= -5 else "Similar to selected group",
        })

    return sorted(gaps, key=lambda item: abs(_to_float(item.get("gap"))), reverse=True)


def _miss_reason(winner: Dict[str, Any], top4: List[Dict[str, Any]]) -> List[str]:
    reasons: List[str] = []
    rank = _to_int(winner.get("rrt_rank"))
    market_rank = _to_int(winner.get("market_rank"), 99)
    price = _to_float(winner.get("market_price"))

    if rank == 5:
        reasons.append("Winner was a boundary miss ranked 5th.")
    elif 6 <= rank <= 8:
        reasons.append("Winner was close but outside the Top 4.")
    elif rank > 8:
        reasons.append("Winner was materially under-ranked by the current selection logic.")

    if market_rank >= 6 and price >= 7:
        reasons.append("Winner had roughie/value characteristics and may need better value-index handling.")
    elif market_rank <= 3:
        reasons.append("Winner was market-supported but still missed by RRT ranking.")

    gaps = _factor_gap_summary(winner, top4)
    positive = [gap for gap in gaps if _to_float(gap.get("gap")) >= 8]
    negative = [gap for gap in gaps if _to_float(gap.get("gap")) <= -8]

    if positive:
        labels = ", ".join(item.get("label") for item in positive[:3])
        reasons.append(f"Winner was stronger than selected runners on: {labels}.")
    if negative:
        labels = ", ".join(item.get("label") for item in negative[:3])
        reasons.append(f"Winner was weaker than selected runners on: {labels}.")

    if not reasons:
        reasons.append("No single dominant miss driver identified.")

    return reasons


def _analyse_race(race_key: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    ranked = _rank_race(rows)
    top1 = ranked[:1]
    top2 = ranked[:2]
    top3 = ranked[:3]
    top4 = ranked[:4]
    top5 = ranked[:5]
    winner = next((item for item in ranked if _to_int(item.get("actual_position")) == 1), None)

    if not winner:
        return {}

    winner_rank = _to_int(winner.get("rrt_rank"))
    top1_hit = winner_rank <= 1
    top2_hit = winner_rank <= 2
    top3_hit = winner_rank <= 3
    top4_hit = winner_rank <= 4
    top5_hit = winner_rank <= 5
    near_miss = 5 <= winner_rank <= 8
    boundary_miss = winner_rank == 5
    false_positives = [item for item in top4 if _to_int(item.get("actual_position"), 999) not in [1, 2, 3]]
    top20_winner = winner_rank <= 20
    roughie_candidate_winner = 5 <= winner_rank <= 20
    roughie_like_winner = roughie_candidate_winner and _to_float(winner.get("market_price")) >= 7
    top4_score_floor = min([_to_float(item.get("final_score")) for item in top4], default=0.0)

    return {
        "race_key": race_key,
        "meeting_id": winner.get("meeting_id"),
        "track": winner.get("track"),
        "meeting_date": winner.get("meeting_date"),
        "race_number": winner.get("race_number"),
        "runner_count": len(ranked),
        "winner": {
            "runner": winner.get("runner_name"),
            "tab_number": winner.get("tab_number"),
            "rrt_rank": winner_rank,
            "final_score": winner.get("final_score"),
            "confidence": winner.get("confidence"),
            "market_price": winner.get("market_price"),
            "market_rank": winner.get("market_rank"),
            "actual_price": winner.get("actual_price"),
        },
        "top1_hit": top1_hit,
        "top2_hit": top2_hit,
        "top3_hit": top3_hit,
        "top4_hit": top4_hit,
        "top5_hit": top5_hit,
        "rank5_incremental_hit": winner_rank == 5,
        "near_miss": near_miss,
        "boundary_miss": boundary_miss,
        "top20_winner": top20_winner,
        "roughie_candidate_winner": roughie_candidate_winner,
        "roughie_like_winner": roughie_like_winner,
        "score_gap_to_top4_floor": round(_to_float(winner.get("final_score")) - top4_score_floor, 2),
        # Detailed runner lists and factor gaps are retained only for Top-4
        # misses, because only those races are used by the miss analysis and
        # Top Misses report. This materially reduces peak memory while
        # preserving all existing analytical outputs.
        "top4": ([
            {
                "runner": item.get("runner_name"),
                "tab_number": item.get("tab_number"),
                "rrt_rank": item.get("rrt_rank"),
                "final_score": item.get("final_score"),
                "market_price": item.get("market_price"),
                "market_rank": item.get("market_rank"),
                "actual_position": item.get("actual_position"),
            }
            for item in top4
        ] if not top4_hit else []),
        "top5": ([
            {
                "runner": item.get("runner_name"),
                "tab_number": item.get("tab_number"),
                "rrt_rank": item.get("rrt_rank"),
                "final_score": item.get("final_score"),
                "market_price": item.get("market_price"),
                "market_rank": item.get("market_rank"),
                "actual_position": item.get("actual_position"),
            }
            for item in top5
        ] if not top4_hit else []),
        "false_positive_count": len(false_positives),
        "false_positives": ([
            {
                "runner": item.get("runner_name"),
                "rrt_rank": item.get("rrt_rank"),
                "final_score": item.get("final_score"),
                "market_price": item.get("market_price"),
                "actual_position": item.get("actual_position"),
            }
            for item in false_positives
        ] if not top4_hit else []),
        "factor_gaps": (_factor_gap_summary(winner, top4) if not top4_hit else []),
        "miss_reasons": ([] if top4_hit else _miss_reason(winner, top4)),
    }


def _factor_gap_rollup(missed_races: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    collector: Dict[str, Dict[str, Any]] = {}
    for race in missed_races:
        for gap in race.get("factor_gaps") or []:
            key = gap.get("factor")
            if not key:
                continue
            collector.setdefault(key, {
                "factor": key,
                "label": gap.get("label"),
                "count": 0,
                "total_gap": 0.0,
                "positive_gap_count": 0,
                "negative_gap_count": 0,
            })
            value = _to_float(gap.get("gap"))
            collector[key]["count"] += 1
            collector[key]["total_gap"] += value
            if value >= 5:
                collector[key]["positive_gap_count"] += 1
            elif value <= -5:
                collector[key]["negative_gap_count"] += 1

    rows = []
    for item in collector.values():
        count = max(_to_int(item.get("count")), 1)
        avg_gap = round(_to_float(item.get("total_gap")) / count, 2)
        rows.append({
            "factor": item.get("factor"),
            "label": item.get("label"),
            "missed_race_count": item.get("count"),
            "average_winner_gap_vs_top4": avg_gap,
            "positive_gap_count": item.get("positive_gap_count"),
            "negative_gap_count": item.get("negative_gap_count"),
            "direction": "Potentially underweighted" if avg_gap >= 3 else "Potentially overweighted" if avg_gap <= -3 else "Neutral",
        })
    return sorted(rows, key=lambda item: abs(_to_float(item.get("average_winner_gap_vs_top4"))), reverse=True)


def _build_selection_recommendations(
    race_count: int,
    near_miss_count: int,
    boundary_miss_count: int,
    roughie_like_winner_count: int,
    false_positive_total: int,
    factor_gap_rollup: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    recommendations: List[Dict[str, Any]] = []
    if race_count <= 0:
        return recommendations

    near_rate = near_miss_count / race_count
    boundary_rate = boundary_miss_count / race_count
    roughie_like_rate = roughie_like_winner_count / race_count
    false_positive_rate = false_positive_total / race_count

    if near_rate >= 0.12:
        recommendations.append({
            "priority": "High",
            "area": "Top 4 Boundary",
            "recommendation": "Test controlled promotion rules within the Top 20, prioritising runners ranked 5th to 8th where factor evidence is strong.",
            "evidence": f"{near_miss_count} races had winners ranked 5th to 8th.",
            "next_step": "Use the v2.23.1 aligned simulator to validate selection and weight changes before any production change.",
        })

    if boundary_rate >= 0.04:
        recommendations.append({
            "priority": "High",
            "area": "Rank 5 Misses",
            "recommendation": "Analyse rank-5 winners as the first candidate for decision-logic optimisation.",
            "evidence": f"{boundary_miss_count} winners were ranked exactly 5th.",
            "next_step": "Test whether rank-5 winners can be promoted using market/value/factor confirmation.",
        })

    if roughie_like_rate >= 0.08:
        recommendations.append({
            "priority": "High",
            "area": "Value / Roughie Logic",
            "recommendation": "Calibrate the existing Value Index to improve detection of higher-priced winners that the model rates competitively.",
            "evidence": f"{roughie_like_winner_count} winners had roughie-like market characteristics.",
            "next_step": "Validate the existing Value Index across rank bands using aligned Simulator and Replay evidence.",
        })

    if false_positive_rate >= 1.5:
        recommendations.append({
            "priority": "Medium",
            "area": "False Positives",
            "recommendation": "Review Top 4 runners that consistently fail to place despite high RRT scores.",
            "evidence": f"Average false positives per race: {round(false_positive_rate, 2)}.",
            "next_step": "Identify whether false positives are driven by weak market, weight, barrier, or track signals.",
        })

    for factor in factor_gap_rollup[:3]:
        avg_gap = _to_float(factor.get("average_winner_gap_vs_top4"))
        if avg_gap >= 3:
            recommendations.append({
                "priority": "Medium",
                "area": factor.get("label"),
                "recommendation": f"Review whether {factor.get('label')} should influence selection promotion more strongly.",
                "evidence": f"Missed winners averaged {avg_gap} points stronger than Top 4 selections on this factor.",
                "next_step": "Use the v2.23.1 promotion gate to test candidate changes before production use.",
            })
        elif avg_gap <= -3:
            recommendations.append({
                "priority": "Medium",
                "area": factor.get("label"),
                "recommendation": f"Review whether {factor.get('label')} is suppressing winners or over-rewarding false positives.",
                "evidence": f"Missed winners averaged {avg_gap} points weaker than Top 4 selections on this factor.",
                "next_step": "Use the v2.23.1 promotion gate to test controlled reduction or gating rules.",
            })

    if not recommendations:
        recommendations.append({
            "priority": "Medium",
            "area": "Selection Stability",
            "recommendation": "No dominant selection miss pattern was found. Continue collecting data and focus on value-index testing.",
            "evidence": "Misses are distributed across several factors rather than one clear driver.",
            "next_step": "Continue collecting native full-field results and review again after additional v2.21.0 native results.",
        })

    return recommendations


def run_selection_intelligence_analysis(
    min_meeting_date: Optional[str] = None,
    max_meeting_date: Optional[str] = None,
    save_result: bool = True,
) -> Dict[str, Any]:
    try:
        depth_summary = _load_selection_depth_summary(
            min_meeting_date=min_meeting_date,
            max_meeting_date=max_meeting_date,
        )
        rows = _load_completed_rows(min_meeting_date=min_meeting_date, max_meeting_date=max_meeting_date)
        grouped_all = _group_by_race(rows)
        grouped = {key: value for key, value in grouped_all.items() if len(value) >= 4}
        excluded_partial_races = len(grouped_all) - len(grouped)
        race_analyses = []
        for race_key, race_rows in grouped.items():
            analysed = _analyse_race(race_key, race_rows)
            if analysed:
                race_analyses.append(analysed)

        race_count = len(race_analyses)
        top1_hit_count = sum(1 for item in race_analyses if item.get("top1_hit"))
        top2_hit_count = sum(1 for item in race_analyses if item.get("top2_hit"))
        top3_hit_count = sum(1 for item in race_analyses if item.get("top3_hit"))
        hit_count = sum(1 for item in race_analyses if item.get("top4_hit"))
        miss_count = race_count - hit_count
        top5_hit_count = sum(1 for item in race_analyses if item.get("top5_hit"))
        top5_miss_count = race_count - top5_hit_count
        near_miss_count = sum(1 for item in race_analyses if item.get("near_miss"))
        boundary_miss_count = sum(1 for item in race_analyses if item.get("boundary_miss"))
        top20_winner_count = sum(1 for item in race_analyses if item.get("top20_winner"))
        roughie_candidate_winner_count = sum(1 for item in race_analyses if item.get("roughie_candidate_winner"))
        roughie_like_winner_count = sum(1 for item in race_analyses if item.get("roughie_like_winner"))
        false_positive_total = sum(_to_int(item.get("false_positive_count")) for item in race_analyses)
        rank_band_counts = {"top_4": 0, "rank_5": 0, "ranks_6_8": 0, "ranks_9_12": 0, "ranks_13_20": 0, "outside_top_20": 0}
        value_index_eligible = 0
        value_index_winners = 0
        promotion_opportunities = 0
        for item in race_analyses:
            rank = _to_int((item.get("winner") or {}).get("rrt_rank"), 999)
            if rank <= 4: rank_band_counts["top_4"] += 1
            elif rank == 5: rank_band_counts["rank_5"] += 1
            elif rank <= 8: rank_band_counts["ranks_6_8"] += 1
            elif rank <= 12: rank_band_counts["ranks_9_12"] += 1
            elif rank <= 20: rank_band_counts["ranks_13_20"] += 1
            else: rank_band_counts["outside_top_20"] += 1
            if 5 <= rank <= 20:
                value_index_eligible += 1
                if item.get("roughie_like_winner"): value_index_winners += 1
            if rank == 5 and abs(_to_float(item.get("score_gap_to_top4_floor"))) <= 1.0:
                promotion_opportunities += 1
        rank_band_distribution = {k: {"count": v, "rate": round((v / race_count) * 100, 2) if race_count else 0.0} for k, v in rank_band_counts.items()}
        missed_races = [item for item in race_analyses if not item.get("top4_hit")]
        top_misses = sorted(
            missed_races,
            key=lambda item: (
                _to_int((item.get("winner") or {}).get("rrt_rank"), 999),
                abs(_to_float(item.get("score_gap_to_top4_floor"))),
            ),
        )[:25]
        factor_gap_rollup = _factor_gap_rollup(missed_races)
        recommendations = _build_selection_recommendations(
            race_count=race_count,
            near_miss_count=near_miss_count,
            boundary_miss_count=boundary_miss_count,
            roughie_like_winner_count=roughie_like_winner_count,
            false_positive_total=false_positive_total,
            factor_gap_rollup=factor_gap_rollup,
        )

        response = {
            "success": True,
            "provider": "RRT Predictor",
            "selection_intelligence_version": SELECTION_INTELLIGENCE_VERSION,
            "report": "selection_intelligence",
            "analysis_only": True,
            "prediction_model_changed": False,
            "generated_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
            "dataset": {
                "runner_rows": depth_summary.get("runner_rows", len(rows)),
                "race_count": depth_summary.get("race_count", race_count),
                "min_meeting_date": depth_summary.get("min_meeting_date"),
                "max_meeting_date": depth_summary.get("max_meeting_date"),
                "capture_scope": "native_full_field_completed_only",
                "excluded_partial_races": depth_summary.get("excluded_partial_races", excluded_partial_races),
            },
            "summary": {
                "top1_hit_count": depth_summary.get("top1_hit_count", top1_hit_count),
                "top1_hit_rate": depth_summary.get("top1_hit_rate", round((top1_hit_count / race_count) * 100, 2) if race_count else 0.0),
                "top2_hit_count": depth_summary.get("top2_hit_count", top2_hit_count),
                "top2_hit_rate": depth_summary.get("top2_hit_rate", round((top2_hit_count / race_count) * 100, 2) if race_count else 0.0),
                "top3_hit_count": depth_summary.get("top3_hit_count", top3_hit_count),
                "top3_hit_rate": depth_summary.get("top3_hit_rate", round((top3_hit_count / race_count) * 100, 2) if race_count else 0.0),
                "top4_hit_count": depth_summary.get("top4_hit_count", hit_count),
                "top4_miss_count": miss_count,
                "top4_hit_rate": depth_summary.get("top4_hit_rate", round((hit_count / race_count) * 100, 2) if race_count else 0.0),
                "top4_miss_rate": round((miss_count / race_count) * 100, 2) if race_count else 0.0,
                "top5_hit_count": depth_summary.get("top5_hit_count", top5_hit_count),
                "top5_miss_count": top5_miss_count,
                "top5_hit_rate": depth_summary.get("top5_hit_rate", round((top5_hit_count / race_count) * 100, 2) if race_count else 0.0),
                "top5_miss_rate": round((top5_miss_count / race_count) * 100, 2) if race_count else 0.0,
                "rank4_incremental_winners": depth_summary.get("rank4_incremental_winners"),
                "rank5_incremental_winners": depth_summary.get("rank5_incremental_winners", boundary_miss_count),
                "rank5_incremental_coverage_rate": depth_summary.get("top5_incremental_gain_vs_top4", round((boundary_miss_count / race_count) * 100, 2) if race_count else 0.0),
                "top5_incremental_gain_vs_top4": depth_summary.get("top5_incremental_gain_vs_top4", round(((top5_hit_count - hit_count) / race_count) * 100, 2) if race_count else 0.0),
                "top4_incremental_gain_vs_top3": depth_summary.get("top4_incremental_gain_vs_top3", round(((hit_count - top3_hit_count) / race_count) * 100, 2) if race_count else 0.0),
                "top5_incremental_gain_vs_top3": depth_summary.get("top5_incremental_gain_vs_top3", round(((top5_hit_count - top3_hit_count) / race_count) * 100, 2) if race_count else 0.0),
                "ranks4_5_incremental_winners": depth_summary.get("ranks4_5_incremental_winners", top5_hit_count - top3_hit_count),
                "near_miss_count": near_miss_count,
                "boundary_miss_count": boundary_miss_count,
                "near_miss_rate": round((near_miss_count / race_count) * 100, 2) if race_count else 0.0,
                "boundary_miss_rate": round((boundary_miss_count / race_count) * 100, 2) if race_count else 0.0,
                "top20_winner_count": top20_winner_count,
                "top20_winner_coverage_rate": round((top20_winner_count / race_count) * 100, 2) if race_count else 0.0,
                "roughie_candidate_winner_count": roughie_candidate_winner_count,
                "roughie_candidate_winner_rate": round((roughie_candidate_winner_count / race_count) * 100, 2) if race_count else 0.0,
                "roughie_like_winner_count": roughie_like_winner_count,
                "roughie_like_winner_rate": round((roughie_like_winner_count / race_count) * 100, 2) if race_count else 0.0,
                "false_positive_total": false_positive_total,
                "avg_false_positives_per_race": round(false_positive_total / race_count, 2) if race_count else 0.0,
                "rank_band_distribution": rank_band_distribution,
                "rank5_sensitivity": {"boundary_winners": boundary_miss_count, "within_one_point_of_top4_floor": promotion_opportunities, "opportunity_rate": round((promotion_opportunities / race_count) * 100, 2) if race_count else 0.0},
                "promotion_opportunity_score": round((promotion_opportunities / max(boundary_miss_count, 1)) * 100, 2),
                "value_index_effectiveness": {"eligible_winners_ranks_5_20": value_index_eligible, "roughie_like_winners": value_index_winners, "roughie_like_share": round((value_index_winners / max(value_index_eligible, 1)) * 100, 2)},
            },
            "factor_gap_rollup": factor_gap_rollup,
            "recommendations": recommendations,
            "top_misses": top_misses,
            "safety_note": "Selection intelligence is analysis-only. Top 5 metrics are comparative display-depth analysis only; no production category logic, scoring weights or live prediction behaviour have been changed.",
        }
        if save_result:
            response["postgres_history"] = save_selection_analysis(response)
        return response
    except Exception as error:
        return {
            "success": False,
            "provider": "RRT Predictor",
            "selection_intelligence_version": SELECTION_INTELLIGENCE_VERSION,
            "report": "selection_intelligence",
            "error": str(error),
        }


def save_selection_analysis(analysis: Dict[str, Any]) -> Dict[str, Any]:
    try:
        execute_sql(
            """
            INSERT INTO rrt_selection_analysis (
                analysis_version, model_version, generated_at, dataset_runner_count, dataset_race_count,
                top4_hit_rate, near_miss_rate, boundary_miss_rate, roughie_like_winner_rate, analysis_json
            )
            VALUES (%s, %s, NOW(), %s, %s, %s, %s, %s, %s, %s::jsonb);
            """,
            (
                analysis.get("selection_intelligence_version"),
                MODEL_VERSION,
                (analysis.get("dataset") or {}).get("runner_rows"),
                (analysis.get("dataset") or {}).get("race_count"),
                (analysis.get("summary") or {}).get("top4_hit_rate"),
                (analysis.get("summary") or {}).get("near_miss_rate"),
                (analysis.get("summary") or {}).get("boundary_miss_rate"),
                (analysis.get("summary") or {}).get("roughie_like_winner_rate"),
                _json_dumps(analysis),
            ),
        )
        return {"success": True, "provider": "PostgreSQL", "message": "Selection intelligence analysis saved."}
    except Exception as error:
        return {"success": False, "provider": "PostgreSQL", "message": "Failed to save selection intelligence analysis.", "error": str(error)}


def get_selection_analysis_history(limit: int = 10) -> Dict[str, Any]:
    try:
        rows = fetch_all(
            """
            SELECT id, analysis_version, model_version, generated_at, dataset_runner_count, dataset_race_count,
                   top4_hit_rate, near_miss_rate, boundary_miss_rate, roughie_like_winner_rate
            FROM rrt_selection_analysis
            ORDER BY generated_at DESC
            LIMIT %s;
            """,
            (limit,),
        )
        return {
            "success": True,
            "provider": "PostgreSQL",
            "selection_intelligence_version": SELECTION_INTELLIGENCE_VERSION,
            "report": "selection_analysis_history",
            "limit": limit,
            "analysis_count": len(rows),
            "analyses": rows,
        }
    except Exception as error:
        return {"success": False, "provider": "PostgreSQL", "selection_intelligence_version": SELECTION_INTELLIGENCE_VERSION, "report": "selection_analysis_history", "error": str(error)}


def get_latest_selection_analysis() -> Dict[str, Any]:
    try:
        row = fetch_one("SELECT analysis_json, generated_at FROM rrt_selection_analysis ORDER BY generated_at DESC LIMIT 1;")
        latest_native = fetch_one("""
            SELECT MAX(updated_at) AS latest_completed_at
            FROM rrt_runner_factor_snapshots
            WHERE actual_position IS NOT NULL
              AND model_version IN ('2.18.3','2.18.4','2.19.0','2.19.1','2.19.2','2.19.3','2.19.4','2.19.5a','2.19.5b','2.19.6','2.20.0','2.20.0a','2.20.1','2.21.0','2.22.0','2.22.1','2.22.2','2.23.0','2.23.1');
        """) or {}
        if (not row) or (latest_native.get("latest_completed_at") and row.get("generated_at") and row.get("generated_at") < latest_native.get("latest_completed_at")):
            return run_selection_intelligence_analysis(save_result=True)
        analysis = row.get("analysis_json") or {}
        if isinstance(analysis, str):
            analysis = json.loads(analysis)
        return {
            "success": True,
            "provider": "PostgreSQL",
            "selection_intelligence_version": SELECTION_INTELLIGENCE_VERSION,
            "report": "latest_selection_analysis",
            "analysis": analysis,
        }
    except Exception as error:
        return {"success": False, "provider": "PostgreSQL", "selection_intelligence_version": SELECTION_INTELLIGENCE_VERSION, "report": "latest_selection_analysis", "error": str(error)}


def get_top_misses(limit: int = 25) -> Dict[str, Any]:
    analysis = run_selection_intelligence_analysis(save_result=False)
    if not analysis.get("success"):
        return analysis
    misses = analysis.get("top_misses") or []
    return {
        "success": True,
        "provider": "RRT Predictor",
        "selection_intelligence_version": SELECTION_INTELLIGENCE_VERSION,
        "report": "top_misses",
        "limit": limit,
        "miss_count": len(misses[:limit]),
        "top_misses": misses[:limit],
        "summary": analysis.get("summary"),
    }


def get_factor_impact_report() -> Dict[str, Any]:
    analysis = run_selection_intelligence_analysis(save_result=False)
    if not analysis.get("success"):
        return analysis
    return {
        "success": True,
        "provider": "RRT Predictor",
        "selection_intelligence_version": SELECTION_INTELLIGENCE_VERSION,
        "report": "factor_impact",
        "factor_gap_rollup": analysis.get("factor_gap_rollup"),
        "recommendations": analysis.get("recommendations"),
        "summary": analysis.get("summary"),
    }


def get_category_analysis() -> Dict[str, Any]:
    analysis = run_selection_intelligence_analysis(save_result=False)
    if not analysis.get("success"):
        return analysis
    summary = analysis.get("summary") or {}
    return {
        "success": True,
        "provider": "RRT Predictor",
        "selection_intelligence_version": SELECTION_INTELLIGENCE_VERSION,
        "report": "category_analysis",
        "analysis_only": True,
        "categories": {
            "selection_depth": {
                "top1_hit_count": summary.get("top1_hit_count"),
                "top1_hit_rate": summary.get("top1_hit_rate"),
                "top2_hit_count": summary.get("top2_hit_count"),
                "top2_hit_rate": summary.get("top2_hit_rate"),
                "top3_hit_count": summary.get("top3_hit_count"),
                "top3_hit_rate": summary.get("top3_hit_rate"),
                "top4_hit_count": summary.get("top4_hit_count"),
                "top4_hit_rate": summary.get("top4_hit_rate"),
                "top5_hit_count": summary.get("top5_hit_count"),
                "top5_hit_rate": summary.get("top5_hit_rate"),
                "top4_incremental_gain_vs_top3": summary.get("top4_incremental_gain_vs_top3"),
                "top5_incremental_gain_vs_top3": summary.get("top5_incremental_gain_vs_top3"),
                "ranks4_5_incremental_winners": summary.get("ranks4_5_incremental_winners"),
            },
            "top5_display_baseline": {
                "top4_hit_count": summary.get("top4_hit_count"),
                "top4_hit_rate": summary.get("top4_hit_rate"),
                "top5_hit_count": summary.get("top5_hit_count"),
                "top5_hit_rate": summary.get("top5_hit_rate"),
                "rank5_incremental_winners": summary.get("rank5_incremental_winners"),
                "top5_incremental_gain_vs_top4": summary.get("top5_incremental_gain_vs_top4"),
            },
            "top4_boundary": {
                "near_miss_count": summary.get("near_miss_count"),
                "near_miss_rate": summary.get("near_miss_rate"),
                "boundary_miss_count": summary.get("boundary_miss_count"),
                "boundary_miss_rate": summary.get("boundary_miss_rate"),
            },
            "roughie_value": {
                "roughie_like_winner_count": summary.get("roughie_like_winner_count"),
                "roughie_like_winner_rate": summary.get("roughie_like_winner_rate"),
            },
            "rank_bands": summary.get("rank_band_distribution"),
            "rank5_sensitivity": summary.get("rank5_sensitivity"),
            "value_index_effectiveness": summary.get("value_index_effectiveness"),
            "false_positives": {
                "false_positive_total": summary.get("false_positive_total"),
                "avg_false_positives_per_race": summary.get("avg_false_positives_per_race"),
            },
        },
        "recommendations": analysis.get("recommendations"),
        "safety_note": "Category analysis is observational only.",
    }
