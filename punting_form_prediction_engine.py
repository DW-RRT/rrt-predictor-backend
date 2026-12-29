from typing import Any, Dict, List, Optional
import time
from contextvars import ContextVar
from place_spread_engine import make_review_evidence, now_utc
from rrt_weight_management import get_active_weight_row, engine_weights

from database import fetch_all, fetch_one
from rrt_new_factors import load_historical_factor_profiles
from profile_cache_engine import cache_profiles_from_form_data, enrich_form_data_with_cached_profiles, refresh_strike_rates

from punting_form_client import (
    get_conditions,
    get_meeting,
    get_meeting_form,
    get_meeting_ratings,
    get_scratchings,
    simplify_conditions_response,
    simplify_form_response,
    simplify_meeting_response,
    simplify_ratings_response,
    simplify_scratchings_response,

)


MODEL_VERSION = "2.23.1"
PREDICTION_TYPE = "RRT Predictor v2.23.1 - Top 5 Display + Autonomous Control + Trifecta Intelligence"

# Each prediction binds one immutable database weight snapshot for all runners,
# weighted breakdowns, multis and persisted metadata. No zero/default fallback.
_SCORING_CONTEXT = ContextVar("rrt_scoring_context", default=None)


def refresh_active_scoring_weights(force: bool = False) -> Dict[str, float]:
    return engine_weights(get_active_weight_row()["weights_json"])


def _scoring_weights() -> Dict[str, float]:
    current = _SCORING_CONTEXT.get()
    return dict(current[1]) if current is not None else refresh_active_scoring_weights()


def get_active_weight_set_version() -> str:
    current = _SCORING_CONTEXT.get()
    return current[0] if current is not None else get_active_weight_row()["model_version"]


PF_AI_STRATEGY = {
    "active": False,
    "weight": 0.00,
    "status": "Monitoring only",
    "purpose": "PF AI values are merged and reported for comparison, but not used in RRT scoring.",
}


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except Exception:
        return default


def safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except Exception:
        return default


def clamp(value: float, minimum: float = 0.0, maximum: float = 100.0) -> float:
    return max(minimum, min(value, maximum))


def normalise_text(value: Any) -> str:
    return (
        str(value or "")
        .upper()
        .replace(".", "")
        .replace("'", "")
        .replace("’", "")
        .replace("-", " ")
        .strip()
    )


def normalise_date(value: Any) -> str:
    text = str(value or "").strip()

    if "T" in text:
        return text.split("T")[0]

    return text[:10]


def record_score(record: Optional[Dict[str, Any]]) -> float:
    if not record:
        return 50.0

    starts = safe_int(record.get("starts"), 0)
    wins = safe_int(record.get("firsts"), 0)
    seconds = safe_int(record.get("seconds"), 0)
    thirds = safe_int(record.get("thirds"), 0)

    if starts <= 0:
        return 50.0

    win_rate = wins / starts
    place_rate = (wins + seconds + thirds) / starts

    return clamp((win_rate * 70) + (place_rate * 30))


def score_last10(last10: Any) -> float:
    text = str(last10 or "").strip().lower().replace("x", "")

    if not text:
        return 50.0

    results = [char for char in text if char.isdigit()]
    recent = results[-6:]

    if not recent:
        return 50.0

    score = 50.0

    for index, result in enumerate(recent):
        recency_multiplier = 1 + (index * 0.06)

        if result == "1":
            score += 9 * recency_multiplier
        elif result == "2":
            score += 7 * recency_multiplier
        elif result == "3":
            score += 5 * recency_multiplier
        elif result in ["4", "5"]:
            score += 2 * recency_multiplier
        elif result in ["6", "7"]:
            score -= 1.5 * recency_multiplier
        elif result in ["8", "9", "0"]:
            score -= 3 * recency_multiplier

    return clamp(score)


def score_price(price_sp: Any) -> float:
    price = safe_float(price_sp, 0)

    if price <= 0:
        return 50.0
    if price <= 2:
        return 100.0
    if price <= 3:
        return 92.0
    if price <= 5:
        return 82.0
    if price <= 8:
        return 70.0
    if price <= 12:
        return 58.0
    if price <= 20:
        return 45.0
    if price <= 40:
        return 32.0

    return 20.0


def score_barrier(barrier: Any, field_size: int) -> float:
    barrier_number = safe_int(barrier, 0)

    if barrier_number <= 0:
        return 50.0

    if field_size <= 8:
        if 1 <= barrier_number <= 4:
            return 85.0
        if barrier_number <= 6:
            return 70.0
        return 55.0

    if 2 <= barrier_number <= 6:
        return 85.0
    if barrier_number in [1, 7, 8]:
        return 72.0
    if 9 <= barrier_number <= 12:
        return 55.0

    return 38.0


def score_weight(weight_kg: Any) -> float:
    weight = safe_float(weight_kg, 56.0)

    if weight <= 52:
        return 88.0
    if weight <= 54:
        return 80.0
    if weight <= 56:
        return 70.0
    if weight <= 58:
        return 60.0
    if weight <= 60:
        return 48.0

    return 36.0


def score_a2e(record: Optional[Dict[str, Any]]) -> float:
    if not record:
        return 50.0

    a2e = safe_float(record.get("a2E"), 0)
    strike_rate = safe_float(record.get("strikeRate"), 0)
    runners = safe_int(record.get("runners"), 0)

    if runners <= 0:
        return 50.0

    a2e_score = clamp(a2e * 50, 0, 100)
    strike_score = clamp(strike_rate * 3, 0, 100)
    sample_confidence = clamp(runners / 100, 0.25, 1.0)

    return clamp(((a2e_score * 0.6) + (strike_score * 0.4)) * sample_confidence)


def score_win_place(win_pct: Any, place_pct: Any) -> float:
    win = safe_float(win_pct, 0)
    place = safe_float(place_pct, 0)

    return clamp((win * 0.65) + (place * 0.35))


def get_track_condition_record(runner: Dict[str, Any], track_condition: str) -> Dict[str, Any]:
    condition = str(track_condition or "").upper()

    if condition.startswith("G"):
        return runner.get("good_record") or {}
    if condition.startswith("S"):
        return runner.get("soft_record") or {}
    if condition.startswith("H"):
        return runner.get("heavy_record") or {}
    if condition.startswith("F"):
        return runner.get("firm_record") or {}
    if condition.startswith("SYN"):
        return runner.get("synthetic_record") or {}

    return {}


def is_barrier_trial_race(race: Dict[str, Any]) -> bool:
    race_name = str(race.get("race_name") or "").lower()
    race_class = str(race.get("race_class") or "").lower()

    return "barrier trial" in race_name or "barrier trial" in race_class


def is_valid_runner(runner: Dict[str, Any]) -> bool:
    name = str(runner.get("horse_name") or "").strip()

    if not name:
        return False

    if runner.get("emergencyIndicator") is True:
        return False

    if runner.get("scratched") is True:
        return False

    return True


def _rating_payload_from_runner(runner: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "pf_ai_score": runner.get("pf_ai_score"),
        "pf_ai_price": runner.get("pf_ai_price"),
        "pf_ai_rank": runner.get("pf_ai_rank"),
        "is_reliable": runner.get("rating_is_reliable"),
        "run_style": runner.get("run_style"),
        "predicted_settle_position": runner.get("predicted_settle_position"),
        "time_rank": runner.get("time_rank"),
        "early_time_rank": runner.get("early_time_rank"),
        "last_600_time_rank": runner.get("last_600_time_rank"),
        "last_400_time_rank": runner.get("last_400_time_rank"),
        "last_200_time_rank": runner.get("last_200_time_rank"),
        "class_change": runner.get("class_change"),
    }


def _runner_factor_key(
    runner: Dict[str, Any],
    race: Optional[Dict[str, Any]] = None,
) -> str:
    race = race or {}
    race_id = str(race.get("race_id") or runner.get("race_id") or "").strip()
    race_number = str(race.get("race_number") or runner.get("race_number") or "").strip()
    runner_id = str(runner.get("runner_id") or "").strip()
    tab_number = str(runner.get("tab_number") or runner.get("number") or "").strip()
    runner_name = normalise_text(runner.get("horse_name") or runner.get("runner"))

    if runner_id and runner_id != "0":
        return f"runner_id:{runner_id}"

    return f"race:{race_id or race_number}|tab:{tab_number}|name:{runner_name}"



def _neutral_speed_profile(source: str, cutoff: str = "") -> Dict[str, Any]:
    result = {"score": 50.0, "completed_runs": 0, "source": source}
    if cutoff:
        result["cutoff_date"] = cutoff
    return result


def _build_speed_profile(rows: List[Dict[str, Any]], cutoff: str, identity_source: str) -> Dict[str, Any]:
    values = [safe_float(row.get("normalised_speed_score"), 50.0) for row in rows[:5]]
    if not values:
        return _neutral_speed_profile("neutral_no_prior_history", cutoff)

    avg3 = sum(values[:3]) / len(values[:3])
    avg5 = sum(values) / len(values)
    best = max(values)
    mean = avg5
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    consistency = clamp(100.0 - (variance ** 0.5) * 2.0)
    score = avg3 * 0.55 + avg5 * 0.25 + best * 0.10 + consistency * 0.10

    return {
        "score": round(clamp(score), 1),
        "completed_runs": len(values),
        "avg_last3": round(avg3, 2),
        "avg_last5": round(avg5, 2),
        "best": round(best, 2),
        "consistency": round(consistency, 2),
        "latest_run_date": rows[0].get("meeting_date"),
        "cutoff_date": cutoff,
        "identity_source": identity_source,
        "source": "pre_race_official_time_history",
        "leakage_safe": True,
    }


def load_meeting_speed_profiles(races: List[Dict[str, Any]], meeting_date: Any) -> Dict[str, Dict[str, Any]]:
    """Load leakage-safe Speed Rating history for all meeting runners in one SQL query."""
    cutoff = normalise_date(meeting_date)
    profiles: Dict[str, Dict[str, Any]] = {}
    if not cutoff:
        return profiles

    runner_ids = set()
    fallback_names = set()
    for race in races:
        for runner in race.get("runners") or []:
            rid = safe_int(runner.get("runner_id"), 0)
            name = normalise_text(runner.get("horse_name") or runner.get("runner"))
            if rid > 0:
                runner_ids.add(rid)
            elif name:
                fallback_names.add(name)

    if not runner_ids and not fallback_names:
        return profiles

    try:
        rows = fetch_all(
            """
            WITH candidates AS (
                SELECT id, runner_id, UPPER(TRIM(COALESCE(runner_name,''))) AS runner_name_key,
                       normalised_speed_score, meeting_date,
                       CASE WHEN runner_id = ANY(%s) THEN 'runner_id' ELSE 'runner_name_fallback' END AS identity_source,
                       CASE WHEN runner_id = ANY(%s) THEN 'ID:' || runner_id::text
                            ELSE 'NAME:' || UPPER(TRIM(COALESCE(runner_name,''))) END AS identity_key
                FROM rrt_runner_speed_history
                WHERE meeting_date < %s
                  AND normalised_speed_score IS NOT NULL
                  AND (runner_id = ANY(%s) OR UPPER(TRIM(COALESCE(runner_name,''))) = ANY(%s))
            ), ranked AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY identity_key ORDER BY meeting_date DESC, id DESC
                ) AS rn
                FROM candidates
            )
            SELECT identity_key, identity_source, normalised_speed_score, meeting_date
            FROM ranked
            WHERE rn <= 5
            ORDER BY identity_key, meeting_date DESC;
            """,
            (list(runner_ids), list(runner_ids), cutoff, list(runner_ids), list(fallback_names)),
        )
    except Exception:
        return profiles

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    sources: Dict[str, str] = {}
    for row in rows:
        key = str(row.get("identity_key") or "")
        if not key:
            continue
        grouped.setdefault(key, []).append(row)
        sources[key] = str(row.get("identity_source") or "runner_id")

    for key, history in grouped.items():
        profiles[key] = _build_speed_profile(history, cutoff, sources.get(key, "runner_id"))
    return profiles


def get_normalised_speed_rating(runner_id: Any, meeting_date: Any = None, runner_name: Any = None) -> Dict[str, Any]:
    """Compatibility lookup retained for non-meeting callers; live prediction uses the batch loader."""
    cutoff = normalise_date(meeting_date)
    rid = safe_int(runner_id, 0)
    name_key = normalise_text(runner_name)
    if not cutoff:
        return _neutral_speed_profile("neutral_missing_meeting_date")
    if rid <= 0 and not name_key:
        return _neutral_speed_profile("neutral_no_identity", cutoff)

    pseudo_runner = {"runner_id": rid, "horse_name": name_key}
    profiles = load_meeting_speed_profiles([{"runners": [pseudo_runner]}], cutoff)
    key = f"ID:{rid}" if rid > 0 else f"NAME:{name_key}"
    return profiles.get(key) or _neutral_speed_profile("neutral_no_prior_history", cutoff)


def score_each_way_profile(runner: Dict[str, Any]) -> float:
    b=runner.get("score_breakdown") or {}
    return round(clamp(safe_float(runner.get("score"))*0.25 + safe_float(b.get("win_place"))*0.25 +
        safe_float(b.get("last10_form"))*0.18 + safe_float(b.get("speed_rating"))*0.12 +
        ((safe_float(b.get("distance_record"))+safe_float(b.get("track_condition_record")))/2)*0.10 +
        safe_float(b.get("market_price"))*0.10),2)


def score_roughie_profile(runner: Dict[str, Any]) -> float:
    b=runner.get("score_breakdown") or {}; price=safe_float(runner.get("price"),0)
    value = 75.0 if 7 <= price <= 20 else 65.0 if 20 < price <= 40 else 50.0 if price > 40 else 35.0
    return round(clamp(safe_float(runner.get("score"))*0.28 + safe_float(b.get("last10_form"))*0.18 +
        safe_float(b.get("speed_rating"))*0.16 + safe_float(b.get("win_place"))*0.14 +
        safe_float(b.get("track_record"))*0.09 + value*0.15),2)


def score_value_index(runner: Dict[str, Any]) -> float:
    """Rank value opportunities inside the meeting Top 20 without changing base production weights."""
    breakdown = runner.get("score_breakdown") or {}
    price = safe_float(runner.get("price"), 0.0)
    market_overlay = 80.0 if 8 <= price <= 20 else 72.0 if 20 < price <= 40 else 58.0 if price > 40 else 42.0
    speed_profile = runner.get("speed_profile") or {}
    speed_trend = safe_float(breakdown.get("speed_rating"), 50.0)
    if safe_int(speed_profile.get("completed_runs"), 0) >= 3:
        speed_trend = clamp(speed_trend + max(-10.0, min(10.0, safe_float(speed_profile.get("avg_last3"), 50.0) - safe_float(speed_profile.get("avg_last5"), 50.0))))
    return round(clamp(
        safe_float(runner.get("roughie_score"), 50.0) * 0.35
        + market_overlay * 0.25
        + speed_trend * 0.20
        + safe_float(breakdown.get("last10_form"), 50.0) * 0.12
        + safe_float(breakdown.get("track_condition_record"), 50.0) * 0.08
    ), 2)


def select_each_way_distinct(all_ranked: List[Dict[str, Any]], top_win: List[Dict[str, Any]], limit: int=4, max_overlap: int=2) -> List[Dict[str, Any]]:
    win_keys={r.get("runner_key") for r in top_win}; ranked=sorted(all_ranked,key=lambda r:r.get("each_way_score",0),reverse=True)
    selected=[r for r in ranked if r.get("runner_key") not in win_keys][:max(0,limit-max_overlap)]
    for r in ranked:
        if len(selected)>=limit: break
        if r.get("runner_key") in {x.get("runner_key") for x in selected}: continue
        if r.get("runner_key") in win_keys and sum(1 for x in selected if x.get("runner_key") in win_keys)>=max_overlap: continue
        selected.append(r)
    return selected[:limit]


def build_weighted_breakdown(score_breakdown: Dict[str, Any]) -> Dict[str, float]:
    weights = _scoring_weights()
    weighted = {
        "last10_form": safe_float(score_breakdown.get("last10_form")) * weights["recent_form_last10"],
        "win_place": safe_float(score_breakdown.get("win_place")) * weights["win_place"],
        "track_record": safe_float(score_breakdown.get("track_record")) * weights["track_record"],
        "distance_record": safe_float(score_breakdown.get("distance_record")) * weights["distance_record"],
        "track_distance_record": safe_float(score_breakdown.get("track_distance_record")) * weights["track_distance_record"],
        "track_condition_record": safe_float(score_breakdown.get("track_condition_record")) * weights["track_condition_record"],
        "trainer": safe_float(score_breakdown.get("trainer")) * weights["trainer_a2e"],
        "jockey": safe_float(score_breakdown.get("jockey")) * weights["jockey_a2e"],
        "trainer_jockey": safe_float(score_breakdown.get("trainer_jockey")) * weights["trainer_jockey_a2e_combo"],
        "barrier": safe_float(score_breakdown.get("barrier")) * weights["barrier"],
        "weight": safe_float(score_breakdown.get("weight")) * weights["weight_carried"],
        "market_price": safe_float(score_breakdown.get("market_price")) * weights["market_price"],
        "speed_rating": safe_float(score_breakdown.get("speed_rating")) * weights["speed_rating"],
        "class_change": safe_float(score_breakdown.get("class_change"),50) * weights["class_change"],
        "form_trend": safe_float(score_breakdown.get("form_trend"),50) * weights["form_trend"],
        "spell_prep": safe_float(score_breakdown.get("spell_prep"),50) * weights["spell_prep"],
    }

    return {
        key: round(value, 4)
        for key, value in weighted.items()
    }


def build_factor_capture_runner(runner: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "runner_key": runner.get("runner_key"),
        "race_id": runner.get("race_id"),
        "race_number": runner.get("race_number"),
        "race_name": runner.get("race_name"),
        "race_title": runner.get("race_title"),
        "distance_m": runner.get("distance_m"),
        "track_condition": runner.get("track_condition"),
        "runner_id": runner.get("runner_id"),
        "tab_number": runner.get("tab_number"),
        "number": runner.get("tab_number"),
        "runner": runner.get("horse_name"),
        "horse_name": runner.get("horse_name"),
        "trainer": runner.get("trainer"),
        "jockey": runner.get("jockey"),
        "barrier": runner.get("barrier"),
        "weight": runner.get("weight_kg"),
        "last10": runner.get("last10"),
        "price": runner.get("price"),
        "market_rank": runner.get("market_rank"),
        "score": runner.get("score"),
        "win_score": runner.get("win_score"),
        "each_way_score": runner.get("each_way_score"),
        "roughie_score": runner.get("roughie_score"),
        "value_index": runner.get("value_index"),
        "top_20_eligible": runner.get("top_20_eligible"),
        "confidence": runner.get("confidence"),
        "score_breakdown": runner.get("score_breakdown"),
        "weighted_breakdown": runner.get("weighted_breakdown"),
        "scoring_weights": _scoring_weights(),
        "active_weight_set_version": get_active_weight_set_version(),
        "speed_profile": runner.get("speed_profile"),
        "meeting_rank": runner.get("meeting_rank"),
        "new_factor_metadata": runner.get("new_factor_metadata"),
        "pf_ai": runner.get("pf_ai") or _rating_payload_from_runner(runner),
        "pf_ai_strategy": runner.get("pf_ai_strategy") or PF_AI_STRATEGY,
        "historical_horse_profile": runner.get("historical_horse_profile"),
        "historical_trainer_profile": runner.get("historical_trainer_profile"),
        "historical_jockey_profile": runner.get("historical_jockey_profile"),
    }




def score_runner(
    runner: Dict[str, Any],
    race: Dict[str, Any],
    field_size: int,
) -> Dict[str, Any]:
    track_condition = race.get("track_condition") or ""

    last10_score = score_last10(runner.get("last10"))
    win_place_score = score_win_place(runner.get("win_pct"), runner.get("place_pct"))
    track_score = record_score(runner.get("track_record"))
    distance_score = record_score(runner.get("distance_record"))
    track_distance_score = record_score(runner.get("track_distance_record"))
    condition_score = record_score(get_track_condition_record(runner, track_condition))

    trainer_score = (
        score_a2e(runner.get("trainer_a2e_last100")) * 0.65
        + score_a2e(runner.get("trainer_a2e_career")) * 0.35
    )

    jockey_score = (
        score_a2e(runner.get("jockey_a2e_last100")) * 0.65
        + score_a2e(runner.get("jockey_a2e_career")) * 0.35
    )

    trainer_jockey_score = (
        score_a2e(runner.get("trainer_jockey_a2e_last100")) * 0.70
        + score_a2e(runner.get("trainer_jockey_a2e_career")) * 0.30
    )

    barrier_score = score_barrier(runner.get("barrier"), field_size)
    weight_score = score_weight(runner.get("weight_kg"))
    market_score = score_price(runner.get("price_sp"))
    speed_profile = runner.get("_speed_profile")
    if not isinstance(speed_profile, dict):
        speed_profile = get_normalised_speed_rating(
            runner.get("runner_id"),
            race.get("meeting_date") or race.get("date") or runner.get("meeting_date"),
            runner.get("horse_name") or runner.get("runner"),
        )
    speed_score = safe_float(speed_profile.get("score"), 50.0)

    new_factors = runner.get("_rrt_new_factors") or {}
    class_change_score = safe_float(new_factors.get("class_change_score"), 50.0)
    form_trend_score = safe_float(new_factors.get("form_trend_score"), 50.0)
    spell_prep_score = safe_float(new_factors.get("spell_prep_score"), 50.0)

    weights = _scoring_weights()
    final_score = (
        class_change_score * weights["class_change"]
        + form_trend_score * weights["form_trend"]
        + spell_prep_score * weights["spell_prep"]
        + last10_score * weights["recent_form_last10"]
        + win_place_score * weights["win_place"]
        + track_score * weights["track_record"]
        + distance_score * weights["distance_record"]
        + track_distance_score * weights["track_distance_record"]
        + condition_score * weights["track_condition_record"]
        + trainer_score * weights["trainer_a2e"]
        + jockey_score * weights["jockey_a2e"]
        + trainer_jockey_score * weights["trainer_jockey_a2e_combo"]
        + barrier_score * weights["barrier"]
        + weight_score * weights["weight_carried"]
        + market_score * weights["market_price"]
        + speed_score * weights["speed_rating"]
    )

    final_score = round(clamp(final_score), 1)

    confidence = round(
        clamp(
            35
            + ((final_score - 40) * 1.25)
            + ((trainer_jockey_score - 50) * 0.08)
            + ((condition_score - 50) * 0.06),
            20,
            95,
        ),
        1,
    )

    price = safe_float(runner.get("price_sp"), 0)

    score_breakdown = {
        "last10_form": round(last10_score, 1),
        "win_place": round(win_place_score, 1),
        "track_record": round(track_score, 1),
        "distance_record": round(distance_score, 1),
        "track_distance_record": round(track_distance_score, 1),
        "track_condition_record": round(condition_score, 1),
        "trainer": round(trainer_score, 1),
        "jockey": round(jockey_score, 1),
        "trainer_jockey": round(trainer_jockey_score, 1),
        "barrier": round(barrier_score, 1),
        "weight": round(weight_score, 1),
        "market_price": round(market_score, 1),
        "speed_rating": round(speed_score, 1),
        "class_change": round(class_change_score, 1),
        "form_trend": round(form_trend_score, 1),
        "spell_prep": round(spell_prep_score, 1),
    }

    weighted_breakdown = build_weighted_breakdown(score_breakdown)

    return {
        **runner,
        "runner_key": _runner_factor_key(runner, race),
        "race_id": race.get("race_id"),
        "race_name": race.get("race_name"),
        "race_number": race.get("race_number"),
        "race_label": f"Race {race.get('race_number')}",
        "race_title": f"Race {race.get('race_number')} – {race.get('race_name')}",
        "distance_m": race.get("distance_m"),
        "track_condition": race.get("track_condition"),
        "score": final_score,
        "confidence": confidence,
        "price": price,
        "market_rank": None,
        "pf_ai": _rating_payload_from_runner(runner),
        "pf_ai_strategy": PF_AI_STRATEGY,
        "score_breakdown": score_breakdown,
        "weighted_breakdown": weighted_breakdown,
        "speed_profile": speed_profile,
        "new_factor_metadata": new_factors,
        "historical_horse_profile": runner.get("historical_horse_profile"),
        "historical_trainer_profile": runner.get("historical_trainer_profile"),
        "historical_jockey_profile": runner.get("historical_jockey_profile"),
        "factor_capture": {
            "runner_key": _runner_factor_key(runner, race),
            "raw_component_scores": score_breakdown,
            "weighted_component_scores": weighted_breakdown,
            "final_score": final_score,
            "confidence": confidence,
            "scoring_weights": _scoring_weights(),
        "active_weight_set_version": get_active_weight_set_version(),
        },
    }


def assign_market_ranks(scored_runners: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    priced = [
        runner for runner in scored_runners
        if safe_float(runner.get("price"), 0) > 0
    ]

    priced_sorted = sorted(priced, key=lambda item: safe_float(item.get("price"), 9999))

    price_rank = {
        id(runner): index + 1
        for index, runner in enumerate(priced_sorted)
    }

    for runner in scored_runners:
        runner["market_rank"] = price_rank.get(id(runner), 99)

    return scored_runners


def format_reason(runner: Dict[str, Any], category: str = "standard") -> str:
    breakdown = runner.get("score_breakdown") or {}
    reasons = []

    if category == "roughie":
        rank = safe_int(runner.get("meeting_rank"), 0)
        if 5 <= rank <= 8:
            reasons.append(f"ranked {rank}th overall and next in line outside the leading Win selections")
        else:
            reasons.append("rates as an outside chance beyond the leading Win selections")

    if safe_float(breakdown.get("last10_form")) >= 70:
        reasons.append("strong recent form profile")

    if safe_float(breakdown.get("track_condition_record")) >= 65:
        reasons.append("suited to the track condition")

    if safe_float(breakdown.get("distance_record")) >= 65:
        reasons.append("positive distance record")

    if safe_float(breakdown.get("trainer_jockey")) >= 65:
        reasons.append("strong trainer/jockey profile")

    if safe_float(breakdown.get("barrier")) >= 80:
        reasons.append("favourable barrier")

    if safe_float(breakdown.get("speed_rating")) >= 70:
        reasons.append("strong normalised speed profile")

    if safe_float(breakdown.get("market_price")) >= 80 and category != "roughie":
        reasons.append("well supported in the market")

    if not reasons:
        reasons.append("balanced profile across the RRT scoring model")

    return ", ".join(reasons).capitalize() + "."


def format_runner(runner: Dict[str, Any], category: str = "standard") -> Dict[str, Any]:
    return {
        "number": runner.get("tab_number"),
        "runner": runner.get("horse_name"),
        "horse_name": runner.get("horse_name"),
        "trainer": runner.get("trainer"),
        "jockey": runner.get("jockey"),
        "barrier": runner.get("barrier"),
        "weight": runner.get("weight_kg"),
        "price": runner.get("price"),
        "market_rank": runner.get("market_rank"),
        "meeting_rank": runner.get("meeting_rank"),
        "selection_rank": runner.get("meeting_rank"),
        "last10": runner.get("last10"),
        "score": runner.get("score"),
        "win_score": runner.get("win_score"),
        "each_way_score": runner.get("each_way_score"),
        "roughie_score": runner.get("roughie_score"),
        "value_index": runner.get("value_index"),
        "top_20_eligible": runner.get("top_20_eligible"),
        "confidence": runner.get("confidence"),

        "race_id": runner.get("race_id"),
        "race_name": runner.get("race_name"),
        "race_number": runner.get("race_number"),
        "race_label": runner.get("race_label"),
        "race_title": runner.get("race_title"),

        "distance_m": runner.get("distance_m"),
        "reason": format_reason(runner, category=category),
        "score_breakdown": runner.get("score_breakdown"),
        "weighted_breakdown": runner.get("weighted_breakdown"),
        "factor_capture": runner.get("factor_capture"),
        "runner_key": runner.get("runner_key"),
        "runner_id": runner.get("runner_id"),
        "tab_number": runner.get("tab_number"),
        "pf_ai": runner.get("pf_ai") or _rating_payload_from_runner(runner),
        "pf_ai_strategy": runner.get("pf_ai_strategy") or PF_AI_STRATEGY,
    }


def score_race(race: Dict[str, Any]) -> List[Dict[str, Any]]:
    if is_barrier_trial_race(race):
        return []

    runners = [
        runner for runner in race.get("runners", [])
        if is_valid_runner(runner)
    ]

    scored = [
        score_runner(runner, race, len(runners))
        for runner in runners
    ]

    scored = assign_market_ranks(scored)

    return sorted(scored, key=lambda item: item.get("score", 0), reverse=True)


def select_roughies(
    all_ranked: List[Dict[str, Any]],
    excluded: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Return meeting ranks 5-8 after excluding the Top 4.

    Roughies are outside chances rather than price-defined long shots. No odds,
    confidence or factor-score threshold is applied. Historical performance is
    monitored separately through results processing and reporting.
    """
    excluded_keys = {
        str(runner.get("runner_key") or f"{runner.get('race_id')}|{runner.get('tab_number')}|{runner.get('horse_name')}")
        for runner in excluded
    }

    candidates: List[Dict[str, Any]] = []
    for runner in all_ranked:
        key = str(runner.get("runner_key") or f"{runner.get('race_id')}|{runner.get('tab_number')}|{runner.get('horse_name')}")
        if key in excluded_keys:
            continue
        candidates.append(runner)
        if len(candidates) >= 4:
            break

    return candidates


def _double_leg_strength(ranked: List[Dict[str, Any]]) -> Dict[str, float]:
    """Calculate a race-leg strength score from the leading selection."""
    if not ranked:
        return {"leg_strength": 0.0, "top_score": 0.0, "top_confidence": 0.0, "score_margin": 0.0}

    top_score = safe_float(ranked[0].get("score"), 0.0)
    top_confidence = safe_float(ranked[0].get("confidence"), 0.0)
    second_score = safe_float(ranked[1].get("score"), top_score) if len(ranked) > 1 else top_score
    score_margin = max(0.0, top_score - second_score)

    # Score and confidence carry most of the signal; separation from the next
    # runner rewards races with a clearer leading selection.
    leg_strength = clamp(
        (top_score * 0.55)
        + (top_confidence * 0.35)
        + (clamp(score_margin * 8.0, 0.0, 100.0) * 0.10)
    )
    return {
        "leg_strength": round(leg_strength, 2),
        "top_score": round(top_score, 2),
        "top_confidence": round(top_confidence, 2),
        "score_margin": round(score_margin, 2),
    }


def build_multis(races: List[Dict[str, Any]]) -> Dict[str, Any]:
    ranked_races: List[Dict[str, Any]] = []

    for race in races:
        ranked = score_race(race)
        if not ranked:
            continue

        strength = _double_leg_strength(ranked)
        ranked_races.append(
            {
                "race_id": race.get("race_id"),
                "race_number": race.get("race_number"),
                "race_label": f"Race {race.get('race_number')}",
                "race_name": race.get("race_name"),
                "race_title": f"Race {race.get('race_number')} – {race.get('race_name')}",
                "distance_m": race.get("distance_m"),
                "leg_strength": strength.get("leg_strength"),
                "top_score": strength.get("top_score"),
                "top_confidence": strength.get("top_confidence"),
                "score_margin": strength.get("score_margin"),
                "trifecta_strength": round(
                    clamp(
                        (sum(safe_float(item.get("score"), 0.0) for item in ranked[:5]) / max(len(ranked[:5]), 1)) * 0.45
                        + (sum(safe_float(item.get("confidence"), 0.0) for item in ranked[:5]) / max(len(ranked[:5]), 1)) * 0.25
                        + (sum(safe_float(item.get("each_way_score"), 0.0) for item in ranked[:5]) / max(len(ranked[:5]), 1)) * 0.30
                    ),
                    2,
                ),
                "selections": [format_runner(runner) for runner in ranked[:5]],
            }
        )

    double_candidates: List[Dict[str, Any]] = []
    for first_index in range(len(ranked_races)):
        for second_index in range(first_index + 1, len(ranked_races)):
            first = ranked_races[first_index]
            second = ranked_races[second_index]
            first_strength = safe_float(first.get("leg_strength"), 0.0) / 100.0
            second_strength = safe_float(second.get("leg_strength"), 0.0) / 100.0
            combined_probability = first_strength * second_strength
            combined_score = (combined_probability ** 0.5) * 100.0
            double_candidates.append(
                {
                    "legs": [first, second],
                    "combined_score": round(combined_score, 2),
                    "combined_probability_index": round(combined_probability * 100.0, 2),
                }
            )

    best_double_candidate = max(
        double_candidates,
        key=lambda item: (
            safe_float(item.get("combined_score"), 0.0),
            -safe_int((item.get("legs") or [{}])[0].get("race_number"), 999),
        ),
        default=None,
    )

    quaddie_candidates: List[Dict[str, Any]] = []
    race_count = len(ranked_races)
    for first_index in range(race_count):
        for second_index in range(first_index + 1, race_count):
            for third_index in range(second_index + 1, race_count):
                for fourth_index in range(third_index + 1, race_count):
                    legs = [
                        ranked_races[first_index],
                        ranked_races[second_index],
                        ranked_races[third_index],
                        ranked_races[fourth_index],
                    ]
                    strengths = [
                        safe_float(leg.get("leg_strength"), 0.0) / 100.0
                        for leg in legs
                    ]
                    combined_probability = 1.0
                    for strength in strengths:
                        combined_probability *= strength
                    combined_score = (combined_probability ** 0.25) * 100.0
                    quaddie_candidates.append(
                        {
                            "legs": legs,
                            "combined_score": round(combined_score, 2),
                            "combined_probability_index": round(combined_probability * 100.0, 4),
                        }
                    )

    best_quaddie_candidate = max(
        quaddie_candidates,
        key=lambda item: (
            safe_float(item.get("combined_score"), 0.0),
            tuple(
                -safe_int(leg.get("race_number"), 999)
                for leg in (item.get("legs") or [])
            ),
        ),
        default=None,
    )

    best_trifecta_candidate = max(
        [race for race in ranked_races if len(race.get("selections") or []) >= 5],
        key=lambda item: (
            safe_float(item.get("trifecta_strength"), 0.0),
            safe_float(item.get("leg_strength"), 0.0),
            -safe_int(item.get("race_number"), 999),
        ),
        default=None,
    )

    return {
        "best_box_trifecta_prediction": {
            "race_id": (best_trifecta_candidate or {}).get("race_id"),
            "race_number": (best_trifecta_candidate or {}).get("race_number"),
            "race_label": (best_trifecta_candidate or {}).get("race_label"),
            "race_name": (best_trifecta_candidate or {}).get("race_name"),
            "race_title": (best_trifecta_candidate or {}).get("race_title"),
            "distance_m": (best_trifecta_candidate or {}).get("distance_m"),
            "trifecta_strength": (best_trifecta_candidate or {}).get("trifecta_strength"),
            "selections": (best_trifecta_candidate or {}).get("selections") or [],
            "box_runner_count": 5 if best_trifecta_candidate else 0,
            "combination_count": 60 if best_trifecta_candidate else 0,
            "selection_method": "Strongest five-runner trifecta profile across all eligible races",
            "status": "Active" if best_trifecta_candidate else "Awaiting an eligible race with five runners",
        },
        "best_double": {
            "legs": (best_double_candidate or {}).get("legs") or [],
            "combined_score": (best_double_candidate or {}).get("combined_score"),
            "combined_probability_index": (best_double_candidate or {}).get("combined_probability_index"),
            "selection_method": "Highest-rated two-race combination across all eligible races",
            "status": "Active" if best_double_candidate else "Awaiting enough eligible races",
        },
        "best_quaddie": {
            "legs": (best_quaddie_candidate or {}).get("legs") or [],
            "combined_score": (best_quaddie_candidate or {}).get("combined_score"),
            "combined_probability_index": (best_quaddie_candidate or {}).get("combined_probability_index"),
            "selection_method": "Highest-rated four-race combination across all eligible races",
            "multi_type": "RRT best four-leg multi",
            "status": "Active" if best_quaddie_candidate else "Awaiting enough eligible races",
        },
    }


def get_meeting_track_from_form_data(form_data: Dict[str, Any]) -> str:
    races = form_data.get("races") or []

    for race in races:
        historical_forms = []

        for runner in race.get("runners") or []:
            historical_forms.extend(runner.get("historical_forms") or [])

        for form in historical_forms:
            track = form.get("track") or form.get("trackName")

            if track:
                return str(track)

    return ""


def get_meeting_date_from_form_data(form_data: Dict[str, Any]) -> str:
    races = form_data.get("races") or []

    for race in races:
        historical_forms = []

        for runner in race.get("runners") or []:
            historical_forms.extend(runner.get("historical_forms") or [])

        for form in historical_forms:
            date_value = (
                form.get("meetingDate")
                or form.get("raceDate")
                or form.get("date")
            )

            if date_value:
                return normalise_date(date_value)

    return ""


def fetch_condition_for_meeting(
    meeting_id: Optional[int],
    form_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    try:
        raw_conditions = get_conditions()
        simplified = simplify_conditions_response(raw_conditions)
        conditions = simplified.get("conditions") or []

        meeting_id_int = safe_int(meeting_id, 0)

        if meeting_id_int > 0:
            for condition in conditions:
                if safe_int(condition.get("meeting_id"), 0) == meeting_id_int:
                    return {
                        **condition,
                        "matched_by": "meeting_id",
                        "conditions_success": simplified.get("success"),
                    }

        form_track = get_meeting_track_from_form_data(form_data or {})
        form_date = get_meeting_date_from_form_data(form_data or {})

        normalised_form_track = normalise_text(form_track)
        normalised_form_date = normalise_date(form_date)

        if normalised_form_track and normalised_form_date:
            for condition in conditions:
                if (
                    normalise_text(condition.get("track")) == normalised_form_track
                    and normalise_date(condition.get("meeting_date")) == normalised_form_date
                ):
                    return {
                        **condition,
                        "matched_by": "track_and_date",
                        "conditions_success": simplified.get("success"),
                    }

        return {
            "track_condition_display": "Not currently supplied.",
            "weather": "Not currently supplied.",
            "matched_by": "not_matched",
            "conditions_success": simplified.get("success"),
        }

    except Exception as error:
        return {
            "track_condition_display": "Not currently supplied.",
            "weather": "Not currently supplied.",
            "matched_by": "conditions_error",
            "conditions_success": False,
            "error": str(error),
        }


def fetch_ratings_for_meeting(
    meeting_id: Optional[int],
) -> Dict[str, Any]:
    try:
        meeting_id_int = safe_int(meeting_id, 0)

        if meeting_id_int <= 0:
            return {
                "success": False,
                "ratings": [],
                "rating_count": 0,
                "matched_by": "invalid_meeting_id",
            }

        raw_ratings = get_meeting_ratings(meeting_id_int)
        simplified = simplify_ratings_response(raw_ratings)

        return {
            **simplified,
            "matched_by": "meeting_id",
        }

    except Exception as error:
        return {
            "success": False,
            "provider": "Punting Form",
            "source": "Punting Form API - Meeting Ratings",
            "ratings": [],
            "rating_count": 0,
            "matched_by": "ratings_error",
            "error": str(error),
        }



def fetch_scratchings_for_meeting(
    meeting_id: Optional[int],
) -> Dict[str, Any]:
    try:
        meeting_id_text = str(safe_int(meeting_id, 0))

        if meeting_id_text == "0":
            return {
                "success": False,
                "provider": "Punting Form",
                "source": "Punting Form API - Updates Scratchings",
                "scratchings": [],
                "scratching_count": 0,
                "matched_by": "invalid_meeting_id",
            }

        raw_scratchings = get_scratchings()
        all_scratchings = simplify_scratchings_response(raw_scratchings)

        meeting_scratchings = [
            scratching for scratching in all_scratchings
            if str(scratching.get("meeting_id") or "").strip() == meeting_id_text
        ]

        return {
            "success": raw_scratchings.get("statusCode") == 200,
            "provider": "Punting Form",
            "source": "Punting Form API - Updates Scratchings",
            "scratchings": meeting_scratchings,
            "scratching_count": len(meeting_scratchings),
            "all_scratchings_count": len(all_scratchings),
            "matched_by": "meeting_id",
            "raw_status_code": raw_scratchings.get("statusCode"),
            "raw_error": raw_scratchings.get("error"),
            "time_stamp": raw_scratchings.get("timeStamp"),
            "process_time": raw_scratchings.get("processTime"),
        }

    except Exception as error:
        return {
            "success": False,
            "provider": "Punting Form",
            "source": "Punting Form API - Updates Scratchings",
            "scratchings": [],
            "scratching_count": 0,
            "matched_by": "scratchings_error",
            "error": str(error),
        }


def build_scratchings_indexes(
    scratchings: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    by_runner_id: Dict[str, Dict[str, Any]] = {}
    by_race_tab: Dict[str, Dict[str, Any]] = {}
    by_race_number_tab: Dict[str, Dict[str, Any]] = {}

    for scratching in scratchings:
        runner_id = str(scratching.get("runner_id") or "").strip()
        race_id = str(scratching.get("race_id") or "").strip()
        race_number = str(scratching.get("race_no") or "").strip()
        tab_number = str(scratching.get("tab_no") or "").strip()

        if runner_id and runner_id != "0":
            by_runner_id[runner_id] = scratching

        if race_id and race_id != "0" and tab_number:
            by_race_tab[f"{race_id}|{tab_number}"] = scratching

        if race_number and tab_number:
            by_race_number_tab[f"{race_number}|{tab_number}"] = scratching

    return {
        "by_runner_id": by_runner_id,
        "by_race_tab": by_race_tab,
        "by_race_number_tab": by_race_number_tab,
    }


def merge_scratchings_into_form_data(
    form_data: Dict[str, Any],
    scratchings_data: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    from place_spread_engine import positive_int
    scratchings = (scratchings_data or {}).get("scratchings") or []
    races = form_data.get("races") or []
    matches = {}
    absent = set()
    unresolved = []
    for scratching in scratchings:
        rid = positive_int(scratching.get("race_id"))
        rn = positive_int(scratching.get("race_no"))
        tab = positive_int(scratching.get("tab_no"))
        runner_id = positive_int(scratching.get("runner_id"))
        candidates = [(i, r) for i, r in enumerate(races)
                      if (rid or rn) and (not rid or positive_int(r.get("race_id")) == rid)
                      and (not rn or positive_int(r.get("race_number")) == rn)]
        if len(candidates) != 1 or not tab:
            unresolved.append(scratching)
            continue
        i, race = candidates[0]
        runners = race.get("runners") or []
        found = [(j, r) for j, r in enumerate(runners) if positive_int(r.get("tab_number")) == tab]
        if len(found) == 1 and (not runner_id or positive_int(found[0][1].get("runner_id")) == runner_id):
            matches[(i, found[0][0])] = scratching
        elif not found and race.get("_scratchings_official_field_verified") is True and not any(
            runner_id and positive_int(r.get("runner_id")) == runner_id for r in runners
        ):
            absent.add((i, tab))
        else:
            unresolved.append(scratching)
    enriched_races = []
    excluded = []
    total = form_scratched = matched = 0
    for i, race in enumerate(races):
        enriched = []
        for j, runner in enumerate(race.get("runners") or []):
            total += 1
            original = runner.get("scratched") is True
            form_scratched += int(original)
            scratching = matches.get((i, j))
            matched += int(scratching is not None)
            scratched = original or scratching is not None
            if scratched:
                excluded.append({"race_id": race.get("race_id"), "race_number": race.get("race_number"),
                    "race_name": race.get("race_name"), "tab_number": runner.get("tab_number"),
                    "runner_id": runner.get("runner_id"), "runner": runner.get("horse_name"),
                    "track": (scratching or {}).get("track"), "scratching_time": (scratching or {}).get("time_stamp"),
                    "deduction": (scratching or {}).get("deduction")})
            enriched.append({**runner, "scratched": scratched, "scratchings_matched": scratching is not None,
                             "scratching_details": scratching})
        enriched_races.append({**race, "runners": enriched})
    return {**form_data, "races": enriched_races, "scratchings_merge": {
        "scratchings_success": bool((scratchings_data or {}).get("success")),
        "scratchings_source": (scratchings_data or {}).get("source"),
        "scratchings_matched_by": (scratchings_data or {}).get("matched_by"),
        "scratchings_available_count": len(scratchings), "form_runner_count": total,
        "form_scratched_count": form_scratched, "scratchings_matched_count": matched,
        "scratchings_excluded_count": len(excluded), "scratchings_already_absent_count": len(absent),
        "scratchings_unmatched_count": len(unresolved), "excluded_scratchings": excluded,
    }}


def fetch_meeting_metadata(
    meeting_id: Optional[int],
) -> Dict[str, Any]:
    try:
        meeting_id_int = safe_int(meeting_id, 0)

        if meeting_id_int <= 0:
            return {
                "success": False,
                "races": [],
                "race_count": 0,
                "matched_by": "invalid_meeting_id",
            }

        raw_meeting = get_meeting(meeting_id_int)
        simplified = simplify_meeting_response(raw_meeting)

        return {
            **simplified,
            "matched_by": "meeting_id",
        }

    except Exception as error:
        return {
            "success": False,
            "provider": "Punting Form",
            "source": "Punting Form API - Meeting",
            "races": [],
            "race_count": 0,
            "matched_by": "meeting_error",
            "error": str(error),
        }


def build_meeting_race_indexes(
    meeting_metadata: Optional[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    by_race_id: Dict[str, Dict[str, Any]] = {}
    by_race_number: Dict[str, Dict[str, Any]] = {}

    for race in (meeting_metadata or {}).get("races") or []:
        race_id = str(race.get("race_id") or "").strip()
        race_number = str(race.get("race_number") or "").strip()

        if race_id:
            by_race_id[race_id] = race

        if race_number:
            by_race_number[race_number] = race

    return {
        "by_race_id": by_race_id,
        "by_race_number": by_race_number,
    }


def merge_meeting_metadata_into_form_data(
    form_data: Dict[str, Any],
    meeting_metadata: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    indexes = build_meeting_race_indexes(meeting_metadata)
    matched_count = 0
    enriched_races = []

    for race in form_data.get("races") or []:
        race_id = str(race.get("race_id") or "").strip()
        race_number = str(race.get("race_number") or "").strip()

        metadata = None

        if race_id:
            metadata = indexes["by_race_id"].get(race_id)

        if not metadata and race_number:
            metadata = indexes["by_race_number"].get(race_number)

        if metadata:
            matched_count += 1
            official_race_name = metadata.get("race_name") or race.get("race_name")
            enriched_races.append(
                {
                    **race,
                    "race_number": metadata.get("race_number") or race.get("race_number"),
                    "race_name": official_race_name,
                    "official_race_name": official_race_name,
                    "provider_race_id": metadata.get("provider_race_id"),
                    "distance_m": metadata.get("distance_m") or race.get("distance_m"),
                    "race_class": metadata.get("race_class") or race.get("race_class"),
                    "prize_money": metadata.get("prize_money") or race.get("prize_money"),
                    "start_time": metadata.get("start_time"),
                    "start_time_utc": metadata.get("start_time_utc"),
                    "age_restrictions": metadata.get("age_restrictions"),
                    "jockey_restrictions": metadata.get("jockey_restrictions"),
                    "weight_type": metadata.get("weight_type"),
                    "description": metadata.get("description"),
                    "race_metadata_source": "Punting Form Meeting API",
                    "_scratchings_official_field_verified": bool(
                        (meeting_metadata or {}).get("success") is True
                        and race_id and race_id != "0"
                        and race_id == str(metadata.get("race_id") or "").strip()
                        and metadata.get("race_number")
                        and metadata.get("runner_count") == len(race.get("runners") or [])
                        and len({str(r.get("tab_number")) for r in race.get("runners") or []}) == len(race.get("runners") or [])
                        and all(safe_int(r.get("tab_number")) > 0 for r in race.get("runners") or [])
                    ),
                }
            )
        else:
            enriched_races.append(
                {
                    **race,
                    "official_race_name": race.get("race_name"),
                    "race_metadata_source": "Punting Form Form API fallback",
                }
            )

    race_count = len(form_data.get("races") or [])

    return {
        **form_data,
        "races": enriched_races,
        "meeting_metadata_merge": {
            "meeting_success": bool((meeting_metadata or {}).get("success")),
            "meeting_source": (meeting_metadata or {}).get("source"),
            "meeting_matched_by": (meeting_metadata or {}).get("matched_by"),
            "meeting_race_count": len((meeting_metadata or {}).get("races") or []),
            "form_race_count": race_count,
            "race_name_matched_count": matched_count,
            "race_name_unmatched_count": max(race_count - matched_count, 0),
            "track": (meeting_metadata or {}).get("track"),
            "meeting_date": (meeting_metadata or {}).get("meeting_date"),
        },
    }


def build_rating_indexes(ratings: List[Dict[str, Any]]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    by_runner_id: Dict[str, Dict[str, Any]] = {}
    by_race_tab: Dict[str, Dict[str, Any]] = {}
    by_race_number_tab: Dict[str, Dict[str, Any]] = {}
    by_name: Dict[str, Dict[str, Any]] = {}

    for rating in ratings:
        runner_id = str(rating.get("runner_id") or "").strip()
        race_id = str(rating.get("race_id") or "").strip()
        race_number = str(rating.get("race_number") or "").strip()
        tab_number = str(rating.get("tab_number") or "").strip()
        runner_name = normalise_text(rating.get("runner_name"))

        if runner_id:
            by_runner_id[runner_id] = rating

        if race_id and tab_number:
            by_race_tab[f"{race_id}|{tab_number}"] = rating

        if race_number and tab_number:
            by_race_number_tab[f"{race_number}|{tab_number}"] = rating

        if race_number and runner_name:
            by_name[f"{race_number}|{runner_name}"] = rating

    return {
        "by_runner_id": by_runner_id,
        "by_race_tab": by_race_tab,
        "by_race_number_tab": by_race_number_tab,
        "by_name": by_name,
    }


def apply_rating_to_runner(
    runner: Dict[str, Any],
    rating: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    if not rating:
        return {
            **runner,
            "ratings_matched": False,
            "pf_ai_score": None,
            "pf_ai_price": None,
            "pf_ai_rank": None,
        }

    return {
        **runner,
        "ratings_matched": True,
        "rating_is_reliable": rating.get("is_reliable"),
        "pf_ai_score": rating.get("pf_ai_score"),
        "pf_ai_price": rating.get("pf_ai_price"),
        "pf_ai_rank": rating.get("pf_ai_rank"),
        "run_style": rating.get("run_style"),
        "predicted_settle_position": rating.get("predicted_settle_position"),
        "average_historical_settle_position": rating.get("average_historical_settle_position"),
        "time_rank": rating.get("time_rank"),
        "time_price": rating.get("time_price"),
        "early_time_rank": rating.get("early_time_rank"),
        "early_time_price": rating.get("early_time_price"),
        "last_600_time_rank": rating.get("last_600_time_rank"),
        "last_600_time_price": rating.get("last_600_time_price"),
        "last_400_time_rank": rating.get("last_400_time_rank"),
        "last_400_time_price": rating.get("last_400_time_price"),
        "last_200_time_rank": rating.get("last_200_time_rank"),
        "last_200_time_price": rating.get("last_200_time_price"),
        "class_change": rating.get("class_change"),
        "ratings_raw": rating.get("raw"),
    }


def merge_ratings_into_form_data(
    form_data: Dict[str, Any],
    ratings_data: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    ratings = (ratings_data or {}).get("ratings") or []
    indexes = build_rating_indexes(ratings)

    matched_count = 0
    total_count = 0
    enriched_races = []

    for race in form_data.get("races") or []:
        enriched_runners = []

        for runner in race.get("runners") or []:
            total_count += 1

            runner_id = str(runner.get("runner_id") or "").strip()
            race_id = str(race.get("race_id") or "").strip()
            race_number = str(race.get("race_number") or "").strip()
            tab_number = str(runner.get("tab_number") or "").strip()
            runner_name = normalise_text(runner.get("horse_name"))

            rating = None

            if runner_id:
                rating = indexes["by_runner_id"].get(runner_id)

            if not rating and race_id and tab_number:
                rating = indexes["by_race_tab"].get(f"{race_id}|{tab_number}")

            if not rating and race_number and tab_number:
                rating = indexes["by_race_number_tab"].get(f"{race_number}|{tab_number}")

            if not rating and race_number and runner_name:
                rating = indexes["by_name"].get(f"{race_number}|{runner_name}")

            if rating:
                matched_count += 1

            enriched_runners.append(
                apply_rating_to_runner(
                    runner=runner,
                    rating=rating,
                )
            )

        enriched_races.append(
            {
                **race,
                "runners": enriched_runners,
            }
        )

    return {
        **form_data,
        "races": enriched_races,
        "ratings_merge": {
            "ratings_success": bool((ratings_data or {}).get("success")),
            "ratings_source": (ratings_data or {}).get("source"),
            "ratings_matched_by": (ratings_data or {}).get("matched_by"),
            "ratings_available_count": len(ratings),
            "ratings_runner_count": total_count,
            "ratings_matched_count": matched_count,
            "ratings_unmatched_count": max(total_count - matched_count, 0),
        },
    }


def condition_track_bias(track_condition: str) -> str:
    condition = str(track_condition or "").upper()

    if "HEAVY" in condition or "HVY" in condition:
        return "Wet Track Influence - Heavy"
    if "SOFT" in condition:
        return "Wet Track Influence - Soft"
    if "GOOD" in condition:
        return "Good Track / Neutral"
    if "SYNTHETIC" in condition:
        return "Synthetic Surface"

    return "Neutral"


def _predict_from_form_data_bound(
    form_data: Dict[str, Any],
    meeting_id: Optional[int] = None,
    condition_data: Optional[Dict[str, Any]] = None,
    ratings_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    races = form_data.get("races") or []
    ratings_merge = form_data.get("ratings_merge") or {}
    meeting_metadata_merge = form_data.get("meeting_metadata_merge") or {}
    scratchings_merge = form_data.get("scratchings_merge") or {}

    meeting_date_for_speed = (condition_data or {}).get("meeting_date") or meeting_metadata_merge.get("meeting_date")
    eligible_races = [
        {**race, "meeting_date": race.get("meeting_date") or meeting_date_for_speed}
        for race in races
        if not is_barrier_trial_race(race)
    ]

    stage_started = time.perf_counter()
    speed_profiles = load_meeting_speed_profiles(eligible_races, meeting_date_for_speed)
    new_factor_profiles = load_historical_factor_profiles(eligible_races, meeting_date_for_speed)
    speed_lookup_seconds = time.perf_counter() - stage_started

    for race in eligible_races:
        for runner in race.get("runners") or []:
            rid = safe_int(runner.get("runner_id"), 0)
            name_key = normalise_text(runner.get("horse_name") or runner.get("runner"))
            identity_key = f"ID:{rid}" if rid > 0 else f"NAME:{name_key}"
            runner["_rrt_new_factors"] = new_factor_profiles.get(identity_key) or {}
            runner["_speed_profile"] = speed_profiles.get(identity_key) or _neutral_speed_profile(
                "neutral_no_prior_history", normalise_date(meeting_date_for_speed)
            )

    stage_started = time.perf_counter()
    all_ranked = []
    for race in eligible_races:
        all_ranked.extend(score_race(race))
    scoring_seconds = time.perf_counter() - stage_started

    all_ranked = sorted(
        all_ranked,
        key=lambda item: item.get("score", 0),
        reverse=True,
    )
    for meeting_rank, runner in enumerate(all_ranked, start=1):
        runner["meeting_rank"] = meeting_rank

    if not all_ranked:
        return {
            "success": False,
            "provider": "Punting Form",
            "message": "No eligible non-barrier-trial races available for prediction.",
            "meeting_id": meeting_id,
            "eligible_race_count": 0,
            "model_version": MODEL_VERSION,
            "prediction_type": PREDICTION_TYPE,
            "ratings_merge": ratings_merge,
            "meeting_metadata_merge": meeting_metadata_merge,
            "scratchings_merge": scratchings_merge,
            "scoring_weights": _scoring_weights(),
        "active_weight_set_version": get_active_weight_set_version(),
            "pf_ai_strategy": PF_AI_STRATEGY,
            "factor_capture": {
                "version": "2.23.1",
                "capture_scope": "native_full_field",
                "status": "not_available",
                "runner_count": 0,
                "runners": [],
            },
        }

    top_20_ranked = all_ranked[:20]
    for runner in all_ranked:
        runner["win_score"] = safe_float(runner.get("score"))
        runner["each_way_score"] = score_each_way_profile(runner)
        runner["roughie_score"] = score_roughie_profile(runner)
        runner["top_20_eligible"] = safe_int(runner.get("meeting_rank"), 999) <= 20
        runner["value_index"] = score_value_index(runner)
    top_5_win = sorted(all_ranked, key=lambda r:r.get("win_score",0), reverse=True)[:5]
    top_5_each_way = select_each_way_distinct(top_20_ranked, top_5_win, limit=5, max_overlap=2)
    excluded_selection_keys = {r.get("runner_key") for r in top_5_win + top_5_each_way}
    roughie_candidate_pool = [
        r for r in top_20_ranked
        if 5 <= safe_int(r.get("meeting_rank"), 999) <= 20
        and r.get("runner_key") not in excluded_selection_keys
    ]
    top_5_roughies = sorted(
        roughie_candidate_pool,
        key=lambda r: (safe_float(r.get("value_index")), safe_float(r.get("roughie_score"))),
        reverse=True,
    )[:5]

    multis = build_multis(eligible_races)

    confidence_average = round(
        sum(safe_float(runner.get("confidence"), 0) for runner in top_5_win)
        / max(len(top_5_win), 1),
        1,
    )

    condition_data = condition_data or {}
    track_condition_display = (
        condition_data.get("track_condition_display")
        or "Not currently supplied."
    )
    weather_display = condition_data.get("weather") or "Not currently supplied."

    return {
        "success": True,
        "provider": "Punting Form",
        "source": "Punting Form API",
        "prediction_type": PREDICTION_TYPE,
        "model_version": MODEL_VERSION,
        "meeting_id": meeting_id,
        "meeting_date": (
            condition_data.get("meeting_date")
            or meeting_metadata_merge.get("meeting_date")
        ),
        "track": (
            condition_data.get("track")
            or (meeting_metadata_merge.get("track") or {}).get("name")
        ),
        "track_condition": track_condition_display,
        "weather": weather_display,
        "track_condition_details": condition_data,
        "ratings_merge": ratings_merge,
        "meeting_metadata_merge": meeting_metadata_merge,
        "scratchings_merge": scratchings_merge,
        "scoring_weights": _scoring_weights(),
        "active_weight_set_version": get_active_weight_set_version(),
        "pf_ai_strategy": PF_AI_STRATEGY,
        "eligible_race_count": len(eligible_races),
        "excluded_barrier_trial_count": len(races) - len(eligible_races),
        "runner_count": len(all_ranked),
        "timings": {
            "speed_rating_batch_lookup_seconds": round(speed_lookup_seconds, 4),
            "runner_scoring_seconds": round(scoring_seconds, 4),
        },
        "prediction_summary": {
            "meeting_strength": "Punting Form API Assessment",
            "confidence_score": confidence_average,
            "track_bias": condition_track_bias(track_condition_display),
            "condition_source": condition_data.get("matched_by") or "not_supplied",
            "ratings_source": ratings_merge.get("ratings_source") or "not_supplied",
            "ratings_matched_count": ratings_merge.get("ratings_matched_count"),
            "ratings_unmatched_count": ratings_merge.get("ratings_unmatched_count"),
            "race_name_source": meeting_metadata_merge.get("meeting_source") or "not_supplied",
            "race_name_matched_count": meeting_metadata_merge.get("race_name_matched_count"),
            "race_name_unmatched_count": meeting_metadata_merge.get("race_name_unmatched_count"),
            "scratchings_source": scratchings_merge.get("scratchings_source") or "not_supplied",
            "scratchings_available_count": scratchings_merge.get("scratchings_available_count"),
            "scratchings_excluded_count": scratchings_merge.get("scratchings_excluded_count"),
            "scratching_impact": (
                "High"
                if safe_int(scratchings_merge.get("scratchings_excluded_count"), 0) >= 5
                else "Moderate"
                if safe_int(scratchings_merge.get("scratchings_excluded_count"), 0) >= 2
                else "Low"
            ),
            "scoring_model": (
                "RRT Punting Form Model v1.3: last10 form, win/place percentage, track record, "
                "distance record, track-distance record, track-condition record, trainer A2E, "
                "jockey A2E, trainer/jockey A2E, barrier, weight and market price. "
                "PF AI ratings are merged for comparison only and are not yet used in scoring. "
                "A single meeting Top 20 ranking feeds Win, Each-Way and Roughie categories, with five selections displayed per category. Roughies are value-ranked opportunities drawn only from meeting ranks 5-20, with no hard odds threshold. "
                "Scratchings are merged from Punting Form Updates Scratchings and excluded before scoring."
            ),
        },
        "factor_capture": {
            "version": "2.23.1",
            "capture_scope": "native_full_field",
            "status": "captured",
            "runner_count": len(all_ranked),
            "race_count": len({str(runner.get("race_id") or runner.get("race_number")) for runner in all_ranked}),
            "runners": [build_factor_capture_runner(runner) for runner in all_ranked],
        },
        "predictions": {
            "top_20_ranked_horses": [
                format_runner(runner)
                for runner in top_20_ranked
            ],
            "roughie_candidate_range": {"minimum_rank": 5, "maximum_rank": 20, "method": "value_index"},
            "top_5_win_bets": [
                format_runner(runner)
                for runner in top_5_win
            ],
            "top_5_each_way_bets": [
                format_runner(runner)
                for runner in top_5_each_way
            ],
            "top_5_roughies": [
                format_runner(runner, category="roughie")
                for runner in top_5_roughies
            ],
            "top_4_win_bets": [
                format_runner(runner)
                for runner in top_5_win[:4]
            ],
            "top_4_each_way_bets": [
                format_runner(runner)
                for runner in top_5_each_way[:4]
            ],
            "top_4_roughies": [
                format_runner(runner, category="roughie")
                for runner in top_5_roughies[:4]
            ],
            **multis,
        },
    }


def predict_from_form_data(form_data: Dict[str, Any], meeting_id: Optional[int]=None,
                           condition_data: Optional[Dict[str, Any]]=None,
                           ratings_data: Optional[Dict[str, Any]]=None) -> Dict[str, Any]:
    started = time.perf_counter()
    row = get_active_weight_row()
    token = _SCORING_CONTEXT.set((row["model_version"], engine_weights(row["weights_json"])))
    elapsed = round(time.perf_counter() - started, 4)
    try:
        result = _predict_from_form_data_bound(form_data, meeting_id, condition_data, ratings_data)
        result.setdefault("timings", {})["active_weights_seconds"] = elapsed
        return result
    finally:
        _SCORING_CONTEXT.reset(token)


def predict_meeting_from_punting_form(
    meeting_id: int,
    race_number: int = 0,
    runs: int = 10,
) -> Dict[str, Any]:
    timings: Dict[str, float] = {}
    total_started = time.perf_counter()

    stage_started = time.perf_counter()
    raw_response = get_meeting_form(meeting_id=meeting_id, race_number=race_number, runs=runs)
    form_data = simplify_form_response(raw_response)
    form_received_at = now_utc()
    timings["punting_form_meeting_form_seconds"] = round(time.perf_counter() - stage_started, 4)

    form_data = {
        **form_data,
        "profile_cache_merge": {
            "status": "deferred_background_refresh",
            "prediction_continued": True,
        },
    }

    stage_started = time.perf_counter()
    meeting_metadata = fetch_meeting_metadata(meeting_id=meeting_id)
    metadata_received_at = now_utc()
    form_data = merge_meeting_metadata_into_form_data(form_data=form_data, meeting_metadata=meeting_metadata)
    timings["meeting_metadata_seconds"] = round(time.perf_counter() - stage_started, 4)

    stage_started = time.perf_counter()
    scratchings_data = fetch_scratchings_for_meeting(meeting_id=meeting_id)
    scratchings_received_at = now_utc()
    form_data = merge_scratchings_into_form_data(form_data=form_data, scratchings_data=scratchings_data)
    timings["scratchings_seconds"] = round(time.perf_counter() - stage_started, 4)

    stage_started = time.perf_counter()
    condition_data = fetch_condition_for_meeting(meeting_id=meeting_id, form_data=form_data)
    timings["conditions_seconds"] = round(time.perf_counter() - stage_started, 4)

    stage_started = time.perf_counter()
    ratings_data = fetch_ratings_for_meeting(meeting_id=meeting_id)
    form_data = merge_ratings_into_form_data(form_data=form_data, ratings_data=ratings_data)
    timings["ratings_seconds"] = round(time.perf_counter() - stage_started, 4)

    stage_started = time.perf_counter()
    result = predict_from_form_data(
        form_data=form_data,
        meeting_id=meeting_id,
        condition_data=condition_data,
        ratings_data=ratings_data,
    )
    timings["prediction_build_seconds"] = round(time.perf_counter() - stage_started, 4)
    timings.update(result.get("timings") or {})
    timings["total_prediction_engine_seconds"] = round(time.perf_counter() - total_started, 4)
    result["timings"] = timings
    # Internal only: the compact public response and stored legacy prediction
    # categories do not change. Failure to capture cannot fail prediction.
    if result.get("success") and race_number == 0:
        try:
            result["_place_spread_review_evidence"] = make_review_evidence(
                form_data, meeting_metadata, form_received_at,
                metadata_received_at, scratchings_received_at, race_number)
        except Exception as error:
            print(f"RRT_PLACE_SPREAD_EVIDENCE_FAILED {type(error).__name__}", flush=True)
    print(f"RRT_PREDICTION_TIMING meeting_id={meeting_id} stages={timings}", flush=True)
    return result


if __name__ == "__main__":
    result = predict_meeting_from_punting_form(
        meeting_id=240369,
        race_number=0,
        runs=10,
    )

    print("Success:", result.get("success"))
    print("Prediction Type:", result.get("prediction_type"))
    print("Model Version:", result.get("model_version"))
    print("Eligible Races:", result.get("eligible_race_count"))
    print("Excluded Barrier Trials:", result.get("excluded_barrier_trial_count"))
    print("Runner Count:", result.get("runner_count"))
    print("Ratings Merge:", result.get("ratings_merge"))
    print("Scratchings Merge:", result.get("scratchings_merge"))

    predictions = result.get("predictions", {})

    print("\nTOP 4 WIN")
    for runner in predictions.get("top_4_win_bets", []):
        print(
            runner.get("race_title"),
            "|",
            runner.get("number"),
            runner.get("runner"),
            "| Score:",
            runner.get("score"),
            "| Confidence:",
            runner.get("confidence"),
            "| PF AI:",
            runner.get("pf_ai"),
        )

    print("\nTOP 4 EACH WAY")
    for runner in predictions.get("top_4_each_way_bets", []):
        print(
            runner.get("race_title"),
            "|",
            runner.get("number"),
            runner.get("runner"),
            "| Score:",
            runner.get("score"),
            "| Confidence:",
            runner.get("confidence"),
            "| PF AI:",
            runner.get("pf_ai"),
        )

    print("\nTOP 4 ROUGHIES")
    for runner in predictions.get("top_4_roughies", []):
        print(
            runner.get("race_title"),
            "|",
            runner.get("number"),
            runner.get("runner"),
            "| Price:",
            runner.get("price"),
            "| Market Rank:",
            runner.get("market_rank"),
            "| Score:",
            runner.get("score"),
            "| Confidence:",
            runner.get("confidence"),
            "| PF AI:",
            runner.get("pf_ai"),
        )

    print("\nDOUBLE")
    for leg in predictions.get("best_double", {}).get("legs", []):
        selections = ", ".join(
            f"{runner.get('number')} {runner.get('runner')}"
            for runner in leg.get("selections", [])
        )
        print(leg.get("race_title"), "|", selections)

    print("\nQUADDIE")
    for leg in predictions.get("best_quaddie", {}).get("legs", []):
        selections = ", ".join(
            f"{runner.get('number')} {runner.get('runner')}"
            for runner in leg.get("selections", [])
        )
        print(leg.get("race_title"), "|", selections)
