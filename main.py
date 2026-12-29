from fastapi import FastAPI, Query, UploadFile, File, Response, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from typing import Any, Dict, List, Optional
import os
import json
import asyncio
from datetime import datetime
from urllib.parse import quote
import time
from place_spread_engine import BACKEND_VERSION, SOURCE_STATUS, PAPER_SCENARIO_VERSION
from place_spread_store import (ENABLED as PLACE_SPREAD_CAPTURE_ENABLED,
    init_place_spread_schema, record_place_spread_review, record_place_result_observation,
    place_spread_report, place_spread_meeting_status)

from punting_form_client import (
    make_request,
    get_conditions,
    get_meeting,
    get_meeting_ratings,
    get_meetings_list,
    simplify_conditions_response,
    simplify_meeting_response,
    simplify_meetings_response,
    simplify_ratings_response,
)

from punting_form_prediction_engine import (
    predict_meeting_from_punting_form,
)

from race_sources.tab_web_scraper import (
    get_tab_web_racelist,
    get_tab_web_meeting_races,
)

from race_sources.racing_australia_client import (
    fetch_racing_australia_meeting,
)

from database_prediction_engine import (
    get_database_countries,
    get_database_race_types,
    get_database_meetings,
    predict_meeting,
)

from database_admin_routes import (
    get_database_status,
    reimport_database,
)

from database_upload_routes import (
    upload_database_excel,
)

from database_manager import (
    get_postgres_status,
    init_postgres_schema,
    get_database_summary,
    save_prediction_snapshot as save_prediction_snapshot_to_postgres,
    save_results_snapshot as save_results_snapshot_to_postgres,
    save_performance_snapshot as save_performance_snapshot_to_postgres,
    save_runner_factor_snapshots as save_runner_factor_snapshots_to_postgres,
    update_runner_factor_results_from_results,
    get_factor_capture_summary,
    load_prediction_snapshot as load_prediction_snapshot_from_postgres,
    get_pending_prediction_snapshots_for_results,
    record_results_retry,
    get_results_processor_summary,
    save_speed_ratings_from_results,
    backfill_speed_ratings_from_saved_results,
    get_speed_rating_summary,
    integrate_speed_ratings_into_factor_snapshots,
)

from database import execute_sql, fetch_one, fetch_all
from rrt_weight_management import (get_active_weight_row, get_rollback_weight_row,
    apply_initial_weight_correction, rollback_weights, FACTOR_KEYS, MODEL_VERSION)

from performance_reports import (
    get_overall_performance_report,
    get_track_performance_report,
    get_best_worst_tracks_report,
    get_rrt_vs_pf_ai_report,
    get_daily_performance_report,
    get_model_version_report,
    get_analytics_summary,
    get_analytics_by_track,
    get_analytics_by_date,
    get_analytics_rrt_vs_pf_ai,
    get_analytics_learning_readiness,
    get_learning_recommendations,
    get_each_way_leaderboards,
    generate_learning_report_html,
    generate_learning_report_pdf_bytes,
    get_systems_report,
    generate_systems_report_html,
)

from historical_importer import (
    import_historical_performance_file,
)

from factor_analysis import (
    get_factor_effectiveness_report,
    get_factor_trend_report,
    get_model_health_report,
    get_freshness_first_up_analysis,
    get_track_condition_audit,
)

from adaptive_weight_recommendations import (
    get_weight_recommendations,
)

from simulator_engine import (
    run_weight_simulation,
    get_simulation_report,
    get_simulation_history,
    get_best_simulations,
    run_default_simulation_suite,
    run_production_calibration,
    get_active_weight_summary,
    run_no_market_comparison,
)

from selection_intelligence import (
    run_selection_intelligence_analysis,
    get_latest_selection_analysis,
    get_selection_analysis_history,
    get_top_misses,
    get_factor_impact_report,
    get_category_analysis,
)

from replay_engine import (
    run_historical_replay,
    get_replay_report,
    get_replay_history,
    get_replay_summary,
)


from promotion_engine import (
    run_promotion_cycle,
    get_promotion_status,
    get_candidate_history,
)

from adaptive_learning_engine import (
    run_adaptive_learning_cycle,
    get_learning_cycle_report,
    get_learning_cycle_history,
    get_learning_recommendation_history,
    get_adaptive_learning_summary,
)


from profile_cache_engine import (
    refresh_meeting_profiles, refresh_strike_rates, get_profile_cache_summary,
    get_historical_horse_leaderboard, get_strike_rate_leaderboard, get_entity_profile,
)

app = FastAPI(
    title="RRT Predictor Backend",
    version=BACKEND_VERSION,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------

WEIGHT_CORRECTION_STATE: Dict[str, Any] = {"ready": False, "status": "pending"}
PLACE_SPREAD_SCHEMA_STATE: Dict[str, Any] = {"ready": False, "status": "pending"}

CACHE_TTL_SECONDS = 300
CACHE: Dict[str, Dict[str, Any]] = {}

PREDICTION_HISTORY: Dict[str, Dict[str, Any]] = {}

AUTO_RESULTS_PROCESSOR_ENABLED = (
    os.getenv("AUTO_RESULTS_PROCESSOR_ENABLED", "true").lower() == "true"
)
AUTO_RESULTS_PROCESSOR_INTERVAL_SECONDS = int(
    os.getenv("AUTO_RESULTS_PROCESSOR_INTERVAL_SECONDS", "3600")
)
AUTO_RESULTS_PROCESSOR_LIMIT = int(
    os.getenv("AUTO_RESULTS_PROCESSOR_LIMIT", "25")
)
AUTO_RESULTS_PROCESSOR_STATE: Dict[str, Any] = {
    "enabled": AUTO_RESULTS_PROCESSOR_ENABLED,
    "interval_seconds": AUTO_RESULTS_PROCESSOR_INTERVAL_SECONDS,
    "limit": AUTO_RESULTS_PROCESSOR_LIMIT,
    "running": False,
    "last_run_at": None,
    "last_result": None,
    "last_error": None,
}

AUTO_ADAPTIVE_CONTROL_ENABLED = (
    os.getenv("AUTO_ADAPTIVE_CONTROL_ENABLED", "true").lower() == "true"
)
AUTO_ADAPTIVE_CONTROL_MIN_INTERVAL_SECONDS = int(
    os.getenv("AUTO_ADAPTIVE_CONTROL_MIN_INTERVAL_SECONDS", "21600")
)
AUTO_ADAPTIVE_CONTROL_STATE: Dict[str, Any] = {
    "enabled": AUTO_ADAPTIVE_CONTROL_ENABLED,
    "minimum_interval_seconds": AUTO_ADAPTIVE_CONTROL_MIN_INTERVAL_SECONDS,
    "last_run_at": None,
    "last_started_monotonic": 0.0,
    "last_learning_cycle_id": None,
    "last_candidate_id": None,
    "last_decision": None,
    "last_result": None,
    "last_error": None,
}



def _cache_get(key: str) -> Optional[Any]:
    item = CACHE.get(key)

    if not item:
        return None

    if time.time() - item["created_at"] > CACHE_TTL_SECONDS:
        CACHE.pop(key, None)
        return None

    return item["data"]


def _cache_set(key: str, data: Any) -> None:
    CACHE[key] = {
        "created_at": time.time(),
        "data": data,
    }


# ---------------------------------------------------------------------
# Racing Australia helpers
# ---------------------------------------------------------------------

def _normalise_name(name: Optional[str]) -> str:
    return (
        (name or "")
        .upper()
        .replace(".", "")
        .replace("'", "")
        .replace("’", "")
        .strip()
    )


def _title_track_name(track: str) -> str:
    return " ".join(
        word.capitalize()
        for word in (track or "").replace("-", " ").split()
    )


def _build_racing_australia_form_url(
    meeting_date: Optional[str],
    state: Optional[str],
    track: Optional[str],
) -> Optional[str]:
    if not meeting_date or not state or not track:
        return None

    try:
        dt = datetime.strptime(meeting_date, "%Y-%m-%d")
        date_key = dt.strftime("%Y%b%d")
        track_key = _title_track_name(track)
        key = f"{date_key},{state.upper()},{track_key}"
        encoded_key = quote(key, safe="")
        return f"https://www.racingaustralia.horse/FreeFields/Form.aspx?Key={encoded_key}"
    except Exception:
        return None


def _get_meeting_date(meeting: Dict[str, Any]) -> Optional[str]:
    return (
        meeting.get("date")
        or meeting.get("meeting_date")
        or meeting.get("race_date")
    )


def _get_track_from_meeting(
    meeting: Dict[str, Any],
    fallback_track: str,
) -> str:
    return (
        meeting.get("meeting_name")
        or meeting.get("track")
        or meeting.get("venue_name")
        or fallback_track
    )


def get_racing_australia_enrichment(
    meeting: Dict[str, Any],
    track: str,
) -> Dict[str, Any]:
    meeting_date = _get_meeting_date(meeting)
    state = meeting.get("state")
    meeting_track = _get_track_from_meeting(meeting, track)

    meeting_url = _build_racing_australia_form_url(
        meeting_date=meeting_date,
        state=state,
        track=meeting_track,
    )

    if not meeting_url:
        return {
            "provider": "Racing Australia",
            "success": False,
            "message": "Unable to build Racing Australia meeting URL.",
            "races": [],
        }

    cache_key = f"ra:{meeting_url}"
    cached = _cache_get(cache_key)

    if cached:
        return cached

    try:
        ra_data = fetch_racing_australia_meeting(meeting_url)

        if not isinstance(ra_data, dict):
            ra_data = {
                "provider": "Racing Australia",
                "success": False,
                "message": "Invalid Racing Australia response.",
                "races": [],
            }

        ra_data["success"] = bool(ra_data.get("races"))
        ra_data["generated_url"] = meeting_url

        _cache_set(cache_key, ra_data)
        return ra_data

    except Exception as error:
        return {
            "provider": "Racing Australia",
            "success": False,
            "message": "Racing Australia enrichment failed.",
            "error": str(error),
            "generated_url": meeting_url,
            "races": [],
        }


def _extract_ra_races(ra_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(ra_data, dict):
        return []

    if isinstance(ra_data.get("races"), list):
        return ra_data.get("races", [])

    meeting = ra_data.get("meeting")

    if isinstance(meeting, dict) and isinstance(meeting.get("races"), list):
        return meeting.get("races", [])

    return []


def _normalise_ra_runner(
    runner: Dict[str, Any],
    index: int,
    scratched_names: set,
) -> Dict[str, Any]:
    horse_name = (
        runner.get("name")
        or runner.get("horse_name")
        or runner.get("runner")
    )

    runner_key = _normalise_name(horse_name)

    jockey = runner.get("jockey")

    if isinstance(jockey, str) and jockey.strip().isdigit():
        jockey = None

    return {
        "number": runner.get("number") or runner.get("runner_number") or index + 1,
        "name": horse_name,
        "horse_name": horse_name,
        "form": runner.get("form"),
        "trainer": runner.get("trainer"),
        "jockey": jockey,
        "weight": runner.get("weight"),
        "barrier": runner.get("barrier"),
        "scratched": (
            runner_key in scratched_names
            or bool(runner.get("scratched"))
        ),
        "source": "Racing Australia",
        "raw": runner,
    }


def _merge_tab_and_ra_meeting(
    tab_meeting: Dict[str, Any],
    ra_data: Dict[str, Any],
) -> Dict[str, Any]:
    races = tab_meeting.get("races") or []
    ra_races = _extract_ra_races(ra_data)

    ra_by_race_number = {
        race.get("race_number"): race
        for race in ra_races
        if race.get("race_number") is not None
    }

    merged_races = []

    for tab_race in races:
        race_number = tab_race.get("race_number")
        ra_race = ra_by_race_number.get(race_number, {})

        tab_scratchings = tab_race.get("scratchings") or []

        scratched_names = {
            _normalise_name(s.get("name"))
            for s in tab_scratchings
            if isinstance(s, dict)
        }

        ra_runners = ra_race.get("runners") or []

        merged_runners = [
            _normalise_ra_runner(
                runner=runner,
                index=index,
                scratched_names=scratched_names,
            )
            for index, runner in enumerate(ra_runners)
            if isinstance(runner, dict)
        ]

        if merged_runners:
            runner_count = len(merged_runners)
            active_runner_count = len(
                [r for r in merged_runners if not r.get("scratched")]
            )
        else:
            runner_count = tab_race.get("runner_count") or 0
            active_runner_count = max(
                0,
                runner_count - len(tab_scratchings),
            )

        merged_races.append({
            **tab_race,
            "runners": merged_runners,
            "runner_count": runner_count,
            "active_runner_count": active_runner_count,
            "ra_race_name": ra_race.get("race_name"),
            "ra_race_distance": ra_race.get("race_distance"),
            "enrichment": {
                "tab": True,
                "racing_australia": bool(merged_runners),
            },
        })

    return {
        **tab_meeting,
        "races": merged_races,
        "enriched": bool(ra_races),
        "provider_stack": (
            ["TAB Web", "Racing Australia"]
            if ra_races
            else ["TAB Web"]
        ),
        "racing_australia": {
            "success": bool(ra_races),
            "race_count": len(ra_races),
            "meeting_url": ra_data.get("meeting_url"),
            "generated_url": ra_data.get("generated_url"),
            "message": ra_data.get("message"),
            "error": ra_data.get("error"),
        },
    }


# ---------------------------------------------------------------------
# Prediction helpers
# ---------------------------------------------------------------------

def _calculate_confidence(
    meeting: Dict[str, Any],
    selected_race: Dict[str, Any],
    scratchings: List[Dict[str, Any]],
) -> int:
    confidence_base = 72

    track_condition = (
        selected_race.get("track_condition")
        or meeting.get("track_condition")
        or ""
    ).upper()

    if track_condition.startswith("HVY") or track_condition.startswith("HEAVY"):
        confidence_base -= 8

    if track_condition.startswith("SOFT"):
        confidence_base -= 4

    if len(scratchings) >= 5:
        confidence_base -= 5

    return max(25, min(confidence_base, 95))


def _parse_weight_kg(weight: Optional[str]) -> Optional[float]:
    if not weight:
        return None

    try:
        cleaned = str(weight).lower().replace("kg", "").strip()
        return float(cleaned)
    except Exception:
        return None


def _score_recent_form(form: Optional[str]) -> int:
    if not form:
        return 0

    form = str(form).lower().replace("x", "")
    recent = form[-5:]

    score = 0

    for result in recent:
        if result == "1":
            score += 8
        elif result == "2":
            score += 6
        elif result == "3":
            score += 4
        elif result in ["4", "5"]:
            score += 2
        elif result in ["6", "7", "8", "9", "0"]:
            score -= 1

    return score


def _score_consistency(form: Optional[str]) -> int:
    if not form:
        return 0

    form = str(form).lower().replace("x", "")
    recent = form[-6:]

    if not recent:
        return 0

    placings = len([r for r in recent if r in ["1", "2", "3"]])

    if placings >= 4:
        return 8

    if placings >= 3:
        return 5

    if placings >= 2:
        return 2

    return 0


def _score_weight(weight: Optional[str]) -> int:
    weight_kg = _parse_weight_kg(weight)

    if weight_kg is None:
        return 0

    if weight_kg <= 54:
        return 5

    if weight_kg <= 56:
        return 3

    if weight_kg <= 58:
        return 1

    if weight_kg >= 61:
        return -3

    return 0


def _score_track_condition(
    track_condition: Optional[str],
    form: Optional[str],
) -> int:
    track = (track_condition or "").upper()
    form_text = str(form or "").lower()

    score = 0

    if "HVY" in track or "HEAVY" in track:
        score -= 3

        if "1" in form_text or "2" in form_text:
            score += 2

    elif "SOFT" in track:
        score -= 1

        if "1" in form_text or "2" in form_text or "3" in form_text:
            score += 2

    elif "GOOD" in track:
        score += 2

    return score


def _score_field_position(index: int, field_size: int) -> int:
    if field_size <= 0:
        return 0

    if index < 3:
        return 2

    if index < 6:
        return 1

    if index >= field_size - 3:
        return -1

    return 0


def _runner_basic_score(
    runner: Dict[str, Any],
    index: int,
    track_condition: Optional[str],
    field_size: int = 0,
) -> int:
    if runner.get("scratched"):
        return 0

    score = 60

    form = runner.get("form")
    weight = runner.get("weight")

    score += _score_recent_form(form)
    score += _score_consistency(form)
    score += _score_weight(weight)
    score += _score_track_condition(track_condition, form)
    score += _score_field_position(index, field_size)

    return max(0, min(score, 99))


def _format_prediction_runner(
    runner: Dict[str, Any],
    confidence_base: int,
    confidence_adjustment: int = 0,
) -> Dict[str, Any]:
    return {
        "number": runner.get("number"),
        "runner": runner.get("name"),
        "horse_name": runner.get("horse_name"),
        "form": runner.get("form"),
        "trainer": runner.get("trainer"),
        "jockey": runner.get("jockey"),
        "weight": runner.get("weight"),
        "score": runner.get("score"),
        "confidence": max(
            10,
            min(95, confidence_base + confidence_adjustment),
        ),
    }


def _rank_basic_predictions(
    selected_race: Dict[str, Any],
    confidence_base: int,
) -> Dict[str, Any]:
    runners = selected_race.get("runners") or []
    track_condition = selected_race.get("track_condition")

    active_runners = [
        r for r in runners
        if r.get("name") and not r.get("scratched")
    ]

    if not active_runners:
        return {
            "top_3_win_bets": [],
            "top_3_each_way_bets": [],
            "top_3_roughies": [],
            "best_win_bet": {
                "runner": "Pending Runner Enrichment",
                "confidence": confidence_base,
            },
            "best_each_way": {
                "runner": "Pending Runner Enrichment",
                "confidence": max(confidence_base - 6, 20),
            },
            "best_roughie": {
                "runner": "Pending Runner Enrichment",
                "confidence": max(confidence_base - 18, 10),
            },
        }

    scored = []

    for index, runner in enumerate(active_runners):
        scored.append({
            **runner,
            "score": _runner_basic_score(
                runner=runner,
                index=index,
                track_condition=track_condition,
                field_size=len(active_runners),
            ),
        })

    scored.sort(key=lambda x: x.get("score", 0), reverse=True)

    top_3_win = scored[:3]
    top_3_each_way = scored[1:4] if len(scored) >= 4 else scored[:3]

    if len(scored) >= 6:
        roughies = scored[-4:-1]
    else:
        roughies = scored[-3:]

    return {
        "top_3_win_bets": [
            _format_prediction_runner(runner, confidence_base, 0)
            for runner in top_3_win
        ],
        "top_3_each_way_bets": [
            _format_prediction_runner(runner, confidence_base, -6)
            for runner in top_3_each_way
        ],
        "top_3_roughies": [
            _format_prediction_runner(runner, confidence_base, -18)
            for runner in roughies
        ],
        "best_win_bet": (
            _format_prediction_runner(top_3_win[0], confidence_base, 0)
            if top_3_win
            else None
        ),
        "best_each_way": (
            _format_prediction_runner(top_3_each_way[0], confidence_base, -6)
            if top_3_each_way
            else None
        ),
        "best_roughie": (
            _format_prediction_runner(roughies[0], confidence_base, -18)
            if roughies
            else None
        ),
    }


def _build_meeting_multis(
    meeting: Dict[str, Any],
) -> Dict[str, Any]:
    races = meeting.get("races") or []

    enriched_races = [
        race for race in races
        if race.get("runners")
    ]

    double_legs = []
    quaddie_legs = []

    for race in enriched_races:
        race_predictions = _rank_basic_predictions(
            selected_race=race,
            confidence_base=70,
        )

        top_win = race_predictions.get("top_3_win_bets") or []

        if not top_win:
            continue

        leg = {
            "race_number": race.get("race_number"),
            "race_name": race.get("race_name"),
            "race_time": race.get("race_time"),
            "selections": top_win[:3],
        }

        double_legs.append(leg)
        quaddie_legs.append(leg)

    return {
        "best_double": {
            "legs": double_legs[:2],
            "status": (
                "Active"
                if len(double_legs) >= 2
                else "Awaiting enough enriched races"
            ),
        },
        "best_quaddie": {
            "legs": quaddie_legs[:4],
            "status": (
                "Active"
                if len(quaddie_legs) >= 4
                else "Awaiting enough enriched races"
            ),
        },
    }


# ---------------------------------------------------------------------
# Route helpers
# ---------------------------------------------------------------------

def _get_tab_racelist_cached(
    country: str,
    race_type: str,
    domestic_only: bool,
) -> Dict[str, Any]:
    cache_key = f"tab_racelist:{country}:{race_type}:{domestic_only}"
    cached = _cache_get(cache_key)

    if cached:
        return cached

    data = get_tab_web_racelist(
        country=country,
        race_type=race_type,
        domestic_only=domestic_only,
    )

    _cache_set(cache_key, data)
    return data


def _get_tab_meeting_cached(
    track: str,
    country: str,
    race_type: str,
) -> Dict[str, Any]:
    cache_key = f"tab_meeting:{country}:{race_type}:{track}"
    cached = _cache_get(cache_key)

    if cached:
        return cached

    data = get_tab_web_meeting_races(
        track=track,
        country=country,
        race_type=race_type,
    )

    _cache_set(cache_key, data)
    return data


# ---------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------

@app.get("/")
def root():
    return {
        "app": "RRT Predictor Backend",
        "status": "running",
        "source": "Stored Excel Database + TAB Web + Racing Australia",
        "version": BACKEND_VERSION,
        "app_version": "1.0.0",
        "backend_version": BACKEND_VERSION,
        "model_version": "2.23.1",
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
        "source": "RRT Predictor Live Race Data",
        "provider": "Race Data API",
        "version": BACKEND_VERSION,
        "app_version": "1.0.0",
        "backend_version": BACKEND_VERSION,
        "model_version": "2.23.1",
        "cache_ttl_seconds": 300,
        "weight_correction_ready": WEIGHT_CORRECTION_STATE["ready"],
        "weight_correction_status": WEIGHT_CORRECTION_STATE["status"],
        "place_spread_engine_version": BACKEND_VERSION,
        "place_spread_capture_enabled": PLACE_SPREAD_CAPTURE_ENABLED,
        "place_spread_schema_ready": PLACE_SPREAD_SCHEMA_STATE["ready"],
        "place_spread_status": "synthetic_paper_simulation" if PLACE_SPREAD_SCHEMA_STATE["ready"] and PLACE_SPREAD_CAPTURE_ENABLED else "paper_capture_unavailable",
        "place_spread_market_type": "place",
        "place_spread_pricing_scenario": PAPER_SCENARIO_VERSION,
        "place_spread_verified_quote_status": SOURCE_STATUS,
        "place_spread_paper_enabled": bool(PLACE_SPREAD_SCHEMA_STATE["ready"] and PLACE_SPREAD_CAPTURE_ENABLED),
        "place_spread_verified_selections_enabled": False
    }


@app.get("/api/route-check")
def api_route_check():
    registered_routes = sorted(
        [
            route.path
            for route in app.routes
            if hasattr(route, "path")
        ]
    )

    required_routes = {
        "/health": True,
        "/api/postgres-status": True,
        "/api/postgres-init": True,
        "/api/postgres-summary": True,
        "/api/import-historical-performance": True,
        "/api/punting-form-meetings": True,
        "/api/punting-form-predict": True,
        "/api/punting-form-results": True,
        "/api/punting-form-performance": True,
        "/api/reports/overall": True,
        "/api/reports/by-track": True,
        "/api/reports/best-worst-tracks": True,
        "/api/reports/rrt-vs-pf-ai": True,
        "/api/reports/daily": True,
        "/api/reports/by-model": True,
        "/api/reports/systems": True,
        "/api/reports/systems-html": True,
        "/api/analytics/summary": True,
        "/api/analytics/by-track": True,
        "/api/analytics/by-date": True,
        "/api/analytics/rrt-vs-pf-ai": True,
        "/api/analytics/learning-readiness": True,
        "/api/learning/recommendations": True,
        "/api/learning/report-html": True,
        "/api/learning/report-pdf": True,
        "/api/factor-capture/summary": True,
        "/api/speed-rating/summary": True,
        "/api/speed-rating/backfill": True,
        "/api/speed-rating/integrate": True,
        "/api/learning/each-way-leaderboards": True,
        "/api/results-processor/status": True,
        "/api/results-processor/run": True,
        "/api/trifecta/summary": True,
        "/api/trifecta/backfill": True,
        "/api/analysis/factor-effectiveness": True,
        "/api/analysis/factor-trends": True,
        "/api/analysis/weight-recommendations": True,
        "/api/analysis/model-health": True,
        "/api/simulator/run": True,
        "/api/simulator/report": True,
        "/api/simulator/history": True,
        "/api/simulator/best": True,
        "/api/simulator/run-default-suite": True,
        "/api/simulator/run-production-calibration": True,
        "/api/model/weights": True,
        "/api/model/promotion-audit": True,
        "/api/model/rollback": True,
        "/api/model/promotion-status": True,
        "/api/model/candidates": True,
        "/api/model/run-promotion-cycle": True,
        "/api/selection-intelligence/run": True,
        "/api/selection-intelligence/latest": True,
        "/api/selection-intelligence/history": True,
        "/api/selection-intelligence/top-misses": True,
        "/api/selection-intelligence/factor-impact": True,
        "/api/selection-intelligence/category-analysis": True,
        "/api/replay/run": True,
        "/api/replay/report": True,
        "/api/replay/history": True,
        "/api/replay/summary": True,
        "/api/adaptive-learning/run": True,
        "/api/adaptive-learning/report": True,
        "/api/adaptive-learning/history": True,
        "/api/adaptive-learning/recommendations": True,
        "/api/adaptive-learning/summary": True,
        "/api/profiles/summary": True,
        "/api/profiles/refresh-meeting": True,
        "/api/profiles/refresh-strike-rates": True,
        "/api/profiles/horses/top": True,
        "/api/profiles/trainers/top": True,
        "/api/profiles/jockeys/top": True,
        "/api/profiles/entity": True,
        "/api/bet-spreads/status": True,
        "/api/bet-spreads/report": True,
        "/api/bet-spreads/meeting": True,
    }

    route_availability = {
        route: route in registered_routes
        for route in required_routes
    }

    return {
        "success": all(route_availability.values()),
        "app": "RRT Predictor Backend",
        "version": BACKEND_VERSION,
        "app_version": "1.0.0",
        "backend_version": BACKEND_VERSION,
        "model_version": "2.23.1",
        "database_schema_version": BACKEND_VERSION,
        "required_routes": route_availability,
        "postgres_routes_available": all(
            route_availability.get(route)
            for route in [
                "/api/postgres-status",
                "/api/postgres-init",
                "/api/postgres-summary",
            ]
        ),
        "report_routes_available": all(
            route_availability.get(route)
            for route in [
                "/api/reports/overall",
                "/api/reports/by-track",
                "/api/reports/best-worst-tracks",
                "/api/reports/rrt-vs-pf-ai",
                "/api/reports/daily",
                "/api/reports/by-model",
                "/api/reports/systems",
                "/api/reports/systems-html",
            ]
        ),
        "analytics_routes_available": all(
            route_availability.get(route)
            for route in [
                "/api/analytics/summary",
                "/api/analytics/by-track",
                "/api/analytics/by-date",
                "/api/analytics/rrt-vs-pf-ai",
                "/api/analytics/learning-readiness",
            ]
        ),
        "learning_routes_available": all(
            route_availability.get(route)
            for route in [
                "/api/learning/recommendations",
                "/api/learning/report-html",
                "/api/learning/report-pdf",
                "/api/learning/each-way-leaderboards",
            ]
        ),
        "factor_capture_routes_available": route_availability.get("/api/factor-capture/summary"),
        "results_processor_routes_available": all(
            route_availability.get(route)
            for route in [
                "/api/results-processor/status",
                "/api/results-processor/run",
            ]
        ),
        "analysis_routes_available": all(
            route_availability.get(route)
            for route in [
                "/api/analysis/factor-effectiveness",
                "/api/analysis/factor-trends",
                "/api/analysis/weight-recommendations",
                "/api/analysis/model-health",
            ]
        ),
        "simulator_routes_available": all(
            route_availability.get(route)
            for route in [
                "/api/simulator/run",
                "/api/simulator/report",
                "/api/simulator/history",
                "/api/simulator/best",
                "/api/simulator/run-default-suite",
                "/api/simulator/run-production-calibration",
                "/api/model/weights",
            ]
        ),
        "selection_intelligence_routes_available": all(
            route_availability.get(route)
            for route in [
                "/api/selection-intelligence/run",
                "/api/selection-intelligence/latest",
                "/api/selection-intelligence/history",
                "/api/selection-intelligence/top-misses",
                "/api/selection-intelligence/factor-impact",
                "/api/selection-intelligence/category-analysis",
            ]
        ),
        "replay_routes_available": all(
            route_availability.get(route)
            for route in [
                "/api/replay/run",
                "/api/replay/report",
                "/api/replay/history",
                "/api/replay/summary",
            ]
        ),
        "adaptive_learning_routes_available": all(
            route_availability.get(route)
            for route in [
                "/api/adaptive-learning/run",
                "/api/adaptive-learning/report",
                "/api/adaptive-learning/history",
                "/api/adaptive-learning/recommendations",
                "/api/adaptive-learning/summary",
            ]
        ),
        "place_spread_routes_available": all(route_availability.get(route) for route in
            ("/api/bet-spreads/status", "/api/bet-spreads/report", "/api/bet-spreads/meeting")),
        "historical_import_available": route_availability.get("/api/import-historical-performance"),
        "registered_route_count": len(registered_routes),
        "registered_routes": registered_routes,
    }

# ---------------------------------------------------------------------
# Historical Profile Intelligence Routes - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

@app.get("/api/profiles/summary")
def api_profiles_summary():
    return get_profile_cache_summary()

@app.get("/api/profiles/refresh-meeting")
def api_profiles_refresh_meeting(meeting_id:int,runs:int=Query(10,ge=1,le=20),include_strike_rates:bool=True):
    return refresh_meeting_profiles(meeting_id=meeting_id,runs=runs,include_strike_rates=include_strike_rates)

@app.get("/api/profiles/refresh-strike-rates")
def api_profiles_refresh_strike_rates(meeting_id:Optional[int]=None,start_date:Optional[str]=None):
    return refresh_strike_rates(meeting_id=meeting_id,start_date=start_date,force=True)

@app.get("/api/profiles/horses/top")
def api_profiles_horses_top(limit:int=Query(20,ge=1,le=100),min_starts:int=Query(5,ge=1)):
    return get_historical_horse_leaderboard(limit=limit,min_starts=min_starts)

@app.get("/api/profiles/trainers/top")
def api_profiles_trainers_top(limit:int=Query(20,ge=1,le=100),min_starts:int=Query(100,ge=1),period:str='last100'):
    return get_strike_rate_leaderboard('trainer',limit,min_starts,period)

@app.get("/api/profiles/jockeys/top", name="profiles_jockeys_top")
@app.get("/api/profiles/jockeys/top/", include_in_schema=False)
@app.get("/api/profiles/jockey/top", include_in_schema=False)
def api_profiles_jockeys_top(limit:int=Query(20,ge=1,le=100),min_starts:int=Query(100,ge=1),period:str='last100'):
    return get_strike_rate_leaderboard('jockey',limit,min_starts,period)

@app.get("/api/profiles/entity")
def api_profiles_entity(entity_type:str,entity_name:Optional[str]=None,entity_id:Optional[int]=None):
    return get_entity_profile(entity_type,entity_name,entity_id)

# ---------------------------------------------------------------------
# PostgreSQL Routes - RRT Predictor v2.9.0
# ---------------------------------------------------------------------

@app.get("/api/postgres-status")
def api_postgres_status():
    return get_postgres_status()


@app.get("/api/postgres-init")
def api_postgres_init():
    result=init_postgres_schema()
    WEIGHT_CORRECTION_STATE.update({"ready":bool(result.get("success")),
        "status":"ready" if result.get("success") else "blocked"})
    spread_schema=result.get("place_spread_schema") or {}
    PLACE_SPREAD_SCHEMA_STATE.update({"ready":bool(spread_schema.get("success")),
        "status":"ready" if spread_schema.get("success") else "blocked"})
    return result


@app.get("/api/postgres-summary")
def api_postgres_summary():
    return get_database_summary()

@app.get("/api/postgres-clean-duplicates")
def api_postgres_clean_duplicates():
    try:
        execute_sql("""
            DELETE FROM rrt_results_snapshots a
            USING rrt_results_snapshots b
            WHERE a.id < b.id
              AND a.meeting_id = b.meeting_id;
        """)

        execute_sql("""
            DELETE FROM rrt_performance_snapshots a
            USING rrt_performance_snapshots b
            WHERE a.id < b.id
              AND a.meeting_id = b.meeting_id
              AND a.model_version = b.model_version;
        """)

        execute_sql("""
            DELETE FROM rrt_prediction_snapshots a
            USING rrt_prediction_snapshots b
            WHERE a.id < b.id
              AND a.meeting_id = b.meeting_id
              AND a.model_version = b.model_version;
        """)

        return {
            "success": True,
            "message": "Duplicate PostgreSQL snapshots cleaned. You can now run /api/postgres-init again."
        }

    except Exception as error:
        return {
            "success": False,
            "error": str(error),
        }


@app.post("/api/import-historical-performance")
async def api_import_historical_performance(
    uploaded_file: UploadFile = File(...),
    dry_run: bool = Query(False),
):
    try:
        file_bytes = await uploaded_file.read()

        return import_historical_performance_file(
            file_bytes=file_bytes,
            filename=uploaded_file.filename or "historical_performance.txt",
            dry_run=dry_run,
        )

    except Exception as error:
        return {
            "success": False,
            "provider": "RRT Predictor",
            "importer_version": "2.9.7",
            "message": "Historical performance import failed.",
            "error": str(error),
        }

# ---------------------------------------------------------------------
# Performance Reporting Routes - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

@app.get("/api/reports/overall")
def api_report_overall():
    return get_overall_performance_report()


@app.get("/api/reports/by-track")
def api_report_by_track():
    return get_track_performance_report()


@app.get("/api/reports/best-worst-tracks")
def api_report_best_worst_tracks(
    limit: int = Query(10),
    min_meetings: int = Query(3, ge=1),
):
    return get_best_worst_tracks_report(limit=limit, min_meetings=min_meetings)


@app.get("/api/reports/rrt-vs-pf-ai")
def api_report_rrt_vs_pf_ai():
    return get_rrt_vs_pf_ai_report()


@app.get("/api/reports/daily")
def api_report_daily():
    return get_daily_performance_report()


@app.get("/api/reports/by-model")
def api_report_by_model():
    return get_model_version_report()


@app.get("/api/reports/systems")
def api_report_systems():
    return get_systems_report()


@app.get("/api/reports/systems-html", response_class=HTMLResponse)
def api_report_systems_html():
    return generate_systems_report_html()


# ---------------------------------------------------------------------
# Performance Analytics Routes - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

@app.get("/api/analytics/summary")
def api_analytics_summary():
    return get_analytics_summary()


@app.get("/api/analytics/by-track")
def api_analytics_by_track(
    min_meetings: int = Query(1),
    limit: int = Query(100),
):
    return get_analytics_by_track(
        min_meetings=min_meetings,
        limit=limit,
    )


@app.get("/api/analytics/by-date")
def api_analytics_by_date(
    limit: int = Query(60),
):
    return get_analytics_by_date(limit=limit)


@app.get("/api/analytics/rrt-vs-pf-ai")
def api_analytics_rrt_vs_pf_ai(
    limit: int = Query(100),
):
    return get_analytics_rrt_vs_pf_ai(limit=limit)


@app.get("/api/analytics/learning-readiness")
def api_analytics_learning_readiness():
    return get_analytics_learning_readiness()


# ---------------------------------------------------------------------
# Learning Centre Routes - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

@app.get("/api/learning/recommendations")
def api_learning_recommendations():
    return get_learning_recommendations()


@app.get("/api/learning/each-way-leaderboards")
def api_learning_each_way_leaderboards(
    min_runners: int = Query(1),
    limit: int = Query(10),
):
    return get_each_way_leaderboards(
        min_runners=min_runners,
        limit=limit,
    )


@app.get("/api/learning/report-html", response_class=HTMLResponse)
def api_learning_report_html():
    return generate_learning_report_html()


@app.get("/api/learning/report-pdf")
def api_learning_report_pdf():
    pdf_bytes = generate_learning_report_pdf_bytes()

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": "attachment; filename=RRT_Predictor_Learning_Report_v2_22_1.pdf"
        },
    )


# ---------------------------------------------------------------------
# Factor Capture Routes - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

@app.get("/api/speed-rating/summary")
def api_speed_rating_summary():
    return get_speed_rating_summary()


@app.get("/api/speed-rating/backfill")
async def api_speed_rating_backfill(
    meeting_limit: int = Query(5, ge=1, le=10),
    limit: Optional[int] = Query(None, ge=1, le=10),
):
    # ``limit`` is retained as a compatibility alias. Both values represent meetings.
    batch_size = limit if limit is not None else meeting_limit
    return await asyncio.to_thread(backfill_speed_ratings_from_saved_results, batch_size)



@app.get("/api/speed-rating/integrate")
def api_speed_rating_integrate():
    return integrate_speed_ratings_into_factor_snapshots()

@app.get("/api/factor-capture/summary")
def api_factor_capture_summary():
    return get_factor_capture_summary()


# ---------------------------------------------------------------------
# Evidence-Based Factor Analysis Routes - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

@app.get("/api/analysis/factor-effectiveness")
def api_analysis_factor_effectiveness():
    return get_factor_effectiveness_report()


@app.get("/api/analysis/factor-trends")
def api_analysis_factor_trends(
    limit: int = Query(30),
):
    return get_factor_trend_report(limit=limit)


@app.get("/api/analysis/weight-recommendations")
def api_analysis_weight_recommendations():
    report = get_weight_recommendations()
    if isinstance(report, dict):
        report["recommendation_version"] = "2.23.1"
        report["analysis_only"] = True
        report["prediction_model_changed"] = False
        report["safety_note"] = (
            "Recommendations are measured against the active calibrated production weights. "
            "They are evaluated through the v2.23.1 Promotion Controller; production weights change only when the configured promotion gates pass and live mode is authorised."
        )
    return report


@app.get("/api/analysis/model-health")
def api_analysis_model_health():
    return get_model_health_report()





@app.get("/api/analysis/freshness-first-up")
def api_analysis_freshness_first_up():
    return get_freshness_first_up_analysis()

@app.get("/api/analysis/track-condition-audit")
def api_analysis_track_condition_audit():
    return get_track_condition_audit()

@app.get("/api/simulator/no-market-comparison")
def api_simulator_no_market_comparison(min_meeting_date: Optional[str]=Query(None), max_meeting_date: Optional[str]=Query(None)):
    return run_no_market_comparison(min_meeting_date=min_meeting_date, max_meeting_date=max_meeting_date)

# ---------------------------------------------------------------------
# Historical Weight Simulation Routes - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

@app.get("/api/simulator/run")
def api_simulator_run(
    simulation_name: str = Query("v2.23.1 analysis-only simulation"),
    notes: str = Query(""),
    min_meeting_date: Optional[str] = Query(None),
    max_meeting_date: Optional[str] = Query(None),
    roughie_min_price: float = Query(7.0),
    roughie_min_market_rank: int = Query(5),
    roughie_min_score: float = Query(50.0),
    last10: Optional[float] = Query(None),
    win_place: Optional[float] = Query(None),
    track_record: Optional[float] = Query(None),
    distance_record: Optional[float] = Query(None),
    track_distance: Optional[float] = Query(None),
    track_condition: Optional[float] = Query(None),
    trainer: Optional[float] = Query(None),
    jockey: Optional[float] = Query(None),
    trainer_jockey: Optional[float] = Query(None),
    barrier: Optional[float] = Query(None),
    weight: Optional[float] = Query(None),
    market: Optional[float] = Query(None),
    speed: Optional[float] = Query(None),
    class_change: Optional[float] = Query(None),
    form_trend: Optional[float] = Query(None),
    spell_prep: Optional[float] = Query(None),
):
    test_weights = {
        key: value
        for key, value in {
            "last10": last10,
            "win_place": win_place,
            "track_record": track_record,
            "distance_record": distance_record,
            "track_distance": track_distance,
            "track_condition": track_condition,
            "trainer": trainer,
            "jockey": jockey,
            "trainer_jockey": trainer_jockey,
            "barrier": barrier,
            "weight": weight,
            "market": market,
            "speed": speed,
            "class_change": class_change, "form_trend": form_trend, "spell_prep": spell_prep,
        }.items()
        if value is not None
    }
    return run_weight_simulation(
        test_weights=test_weights or None,
        simulation_name=simulation_name,
        notes=notes,
        min_meeting_date=min_meeting_date,
        max_meeting_date=max_meeting_date,
        roughie_min_price=roughie_min_price,
        roughie_min_market_rank=roughie_min_market_rank,
        roughie_min_score=roughie_min_score,
        save_result=True,
    )


@app.get("/api/simulator/report")
def api_simulator_report(simulation_id: Optional[str] = Query(None)):
    return get_simulation_report(simulation_id=simulation_id)



@app.get("/api/simulator/run-default-suite")
async def api_simulator_run_default_suite(
    min_meeting_date: Optional[str] = Query(None),
    max_meeting_date: Optional[str] = Query(None),
):
    return await asyncio.to_thread(
        run_default_simulation_suite,
        min_meeting_date,
        max_meeting_date,
    )


@app.get("/api/simulator/run-production-calibration")
def api_simulator_run_production_calibration(
    min_meeting_date: Optional[str] = Query(None),
    max_meeting_date: Optional[str] = Query(None),
):
    return run_production_calibration(
        min_meeting_date=min_meeting_date,
        max_meeting_date=max_meeting_date,
    )


@app.get("/api/model/weights")
def api_model_weights():
    try:
        active = get_active_weight_row()
        rollback = get_rollback_weight_row()
        active_weights = active["weights_json"]
        rollback_weights = rollback.get("weights_json") or {}
        promotion_status = get_promotion_status()
        return {"success":True,"model_version":MODEL_VERSION,"active_weight_set":active["model_version"],
                "active_weights":active_weights,"rollback_weight_set":rollback.get("model_version"),
                "rollback_weights":rollback_weights,"active_weight_total":round(sum(active_weights.values()),2),
                "rollback_weight_total":round(sum(rollback_weights.values()),2),
                "factor_count":len(FACTOR_KEYS),"weight_validation_passed":True,
                "nonzero_factor_count":sum(v>0 for v in active_weights.values()),
                "automatic_weight_changes_enabled":bool(promotion_status.get("automatic_weight_changes_enabled")),
                "promotion_mode":promotion_status.get("promotion_mode"),"shadow_mode_active":promotion_status.get("shadow_mode_active"),
                "last_promoted_by_cycle_id":active.get("promoted_by_cycle_id")}
    except Exception as error:
        return {"success":False,"model_version":MODEL_VERSION,"weight_validation_passed":False,"message":str(error)}


@app.get("/api/model/promotion-audit")
def api_model_promotion_audit(limit: int = Query(20)):
    rows = fetch_all("SELECT promotion_id,cycle_id,from_weight_set,to_weight_set,decision,applied,rollback_available,created_at FROM rrt_weight_promotion_audit ORDER BY created_at DESC LIMIT %s;", (max(1,min(limit,100)),))
    return {"success":True,"model_version":"2.23.1","audit_count":len(rows),"audits":rows}

@app.get("/api/model/promotion-status")
def api_model_promotion_status():
    return get_promotion_status()


@app.get("/api/model/candidates")
def api_model_candidates(limit: int = Query(20)):
    return get_candidate_history(limit=limit)


@app.post("/api/model/run-promotion-cycle")
def api_model_run_promotion_cycle(
    cycle_id: Optional[str] = Query(None),
    candidate_name: str = Query("v2.23.1 autonomous promotion candidate"),
):
    return run_promotion_cycle(cycle_id=cycle_id, candidate_name=candidate_name, save_result=True)


@app.get("/api/model/rollback")
def api_model_rollback():
    try:
        return rollback_weights()
    except Exception as error:
        return {"success":False,"message":str(error)}


@app.get("/api/simulator/history")
def api_simulator_history(limit: int = Query(20)):
    return get_simulation_history(limit=limit)


@app.get("/api/simulator/best")
def api_simulator_best(limit: int = Query(10)):
    return get_best_simulations(limit=limit)




# ---------------------------------------------------------------------
# Selection Intelligence Routes - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

@app.get("/api/selection-intelligence/run")
def api_selection_intelligence_run(
    min_meeting_date: Optional[str] = Query(None),
    max_meeting_date: Optional[str] = Query(None),
):
    return run_selection_intelligence_analysis(
        min_meeting_date=min_meeting_date,
        max_meeting_date=max_meeting_date,
        save_result=True,
    )


@app.get("/api/selection-intelligence/latest")
def api_selection_intelligence_latest():
    return get_latest_selection_analysis()


@app.get("/api/selection-intelligence/history")
def api_selection_intelligence_history(limit: int = Query(10)):
    return get_selection_analysis_history(limit=limit)


@app.get("/api/selection-intelligence/top-misses")
def api_selection_intelligence_top_misses(limit: int = Query(25)):
    return get_top_misses(limit=limit)


@app.get("/api/selection-intelligence/factor-impact")
def api_selection_intelligence_factor_impact():
    return get_factor_impact_report()


@app.get("/api/selection-intelligence/category-analysis")
def api_selection_intelligence_category_analysis():
    return get_category_analysis()


# ---------------------------------------------------------------------
# Native Adaptive Learning Routes - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

@app.get("/api/adaptive-learning/run")
def api_adaptive_learning_run(
    cycle_name: str = Query("v2.23.1 autonomous adaptive learning cycle"),
):
    return run_adaptive_learning_cycle(cycle_name=cycle_name, save_result=True)


@app.get("/api/adaptive-learning/report")
def api_adaptive_learning_report(cycle_id: Optional[str] = Query(None)):
    return get_learning_cycle_report(cycle_id=cycle_id)


@app.get("/api/adaptive-learning/history")
def api_adaptive_learning_history(limit: int = Query(20)):
    return get_learning_cycle_history(limit=limit)


@app.get("/api/adaptive-learning/recommendations")
def api_adaptive_learning_recommendations(limit: int = Query(100)):
    return get_learning_recommendation_history(limit=limit)


@app.get("/api/adaptive-learning/summary")
def api_adaptive_learning_summary():
    return get_adaptive_learning_summary()


# ---------------------------------------------------------------------
# Historical Replay Engine Routes - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

@app.get("/api/replay/run")
def api_replay_run(
    replay_name: str = Query("v2.23.1 production-versus-candidate replay"),
    min_meeting_date: Optional[str] = Query(None),
    max_meeting_date: Optional[str] = Query(None),
    model_version: Optional[str] = Query(None),
    include_selections: bool = Query(False),
    last10: Optional[float] = Query(None),
    win_place: Optional[float] = Query(None),
    track_record: Optional[float] = Query(None),
    distance_record: Optional[float] = Query(None),
    track_distance: Optional[float] = Query(None),
    track_condition: Optional[float] = Query(None),
    trainer: Optional[float] = Query(None),
    jockey: Optional[float] = Query(None),
    trainer_jockey: Optional[float] = Query(None),
    barrier: Optional[float] = Query(None),
    weight: Optional[float] = Query(None),
    market: Optional[float] = Query(None),
    speed: Optional[float] = Query(None),
    class_change: Optional[float] = Query(None),
    form_trend: Optional[float] = Query(None),
    spell_prep: Optional[float] = Query(None),
):
    test_weights = {
        key: value for key, value in {
            "last10": last10, "win_place": win_place, "track_record": track_record,
            "distance_record": distance_record, "track_distance": track_distance,
            "track_condition": track_condition, "trainer": trainer, "jockey": jockey,
            "trainer_jockey": trainer_jockey, "barrier": barrier, "weight": weight,
            "market": market,
            "speed": speed,
            "class_change": class_change, "form_trend": form_trend, "spell_prep": spell_prep,
        }.items() if value is not None
    }
    return run_historical_replay(
        replay_name=replay_name, test_weights=test_weights or None,
        min_meeting_date=min_meeting_date, max_meeting_date=max_meeting_date,
        model_version=model_version, save_result=True,
        include_selections=include_selections,
    )


@app.get("/api/replay/report")
def api_replay_report(replay_id: Optional[str] = Query(None)):
    return get_replay_report(replay_id=replay_id)


@app.get("/api/replay/history")
def api_replay_history(limit: int = Query(20)):
    return get_replay_history(limit=limit)


@app.get("/api/replay/summary")
def api_replay_summary():
    return get_replay_summary()


# ---------------------------------------------------------------------
# Stored Excel Database Routes
# ---------------------------------------------------------------------

@app.get("/api/database-countries")
def api_database_countries():
    countries = get_database_countries()

    return {
        "success": True,
        "source": "RRT Stored Race Database",
        "countries": countries,
        "country_count": len(countries),
    }


@app.get("/api/database-race-types")
def api_database_race_types(country: Optional[str] = Query(None)):
    race_types = get_database_race_types(country=country)

    return {
        "success": True,
        "source": "RRT Stored Race Database",
        "country": country,
        "race_types": race_types,
        "race_type_count": len(race_types),
    }


@app.get("/api/database-races")
def api_database_races(
    country: Optional[str] = Query(None),
    race_type: Optional[str] = Query(None),
):
    meetings = get_database_meetings(
        country=country,
        race_type=race_type,
    )

    return {
        "success": True,
        "provider": "RRT Stored Race Database",
        "source": "Uploaded Excel",
        "country": country,
        "race_type": race_type,
        "meeting_count": len(meetings),
        "meetings": meetings,
    }


@app.get("/api/database-predict")
def api_database_predict(track: str):
    return predict_meeting(track)

@app.get("/api/database-status")
def api_database_status():
    return get_database_status()


@app.post("/api/database-reimport")
def api_database_reimport():
    return reimport_database()

# ---------------------------------------------------------------------
# Database Upload Route
# ---------------------------------------------------------------------

@app.post("/api/database-upload")
async def api_database_upload(
    uploaded_file: UploadFile = File(...)
):
    return upload_database_excel(uploaded_file)

# ---------------------------------------------------------------------
# Original TAB / Racing Australia Routes
# ---------------------------------------------------------------------

@app.get("/api/races")
def api_races(
    country: str = Query("Australia"),
    race_type: str = Query("Horse"),
    domestic_only: bool = Query(False),
):
    data = _get_tab_racelist_cached(
        country=country,
        race_type=race_type,
        domestic_only=domestic_only,
    )

    return {
        "success": not bool(data.get("error")),
        "provider": data.get("provider"),
        "source": data.get("source"),
        "country": country,
        "race_type": race_type,
        "domestic_only": domestic_only,
        "meeting_count": data.get("meeting_count"),
        "meetings": data.get("meetings"),
        "message": data.get("message"),
        "error": data.get("error"),
        "cache_ttl_seconds": CACHE_TTL_SECONDS,
    }


@app.get("/api/meeting")
def api_meeting(
    track: str,
    country: str = Query("Australia"),
    race_type: str = Query("Horse"),
    enrich: bool = Query(True),
):
    tab_meeting = _get_tab_meeting_cached(
        track=track,
        country=country,
        race_type=race_type,
    )

    if not tab_meeting:
        return {
            "success": False,
            "message": "Meeting not found.",
        }

    if not enrich:
        return {
            "success": True,
            "provider": tab_meeting.get("provider"),
            "source": tab_meeting.get("source"),
            "track": track,
            "country": country,
            "race_type": race_type,
            "meeting": tab_meeting,
        }

    ra_data = get_racing_australia_enrichment(
        meeting=tab_meeting,
        track=track,
    )

    merged_meeting = _merge_tab_and_ra_meeting(
        tab_meeting=tab_meeting,
        ra_data=ra_data,
    )

    return {
        "success": True,
        "provider": "TAB Web + Racing Australia",
        "source": "Merged",
        "track": track,
        "country": country,
        "race_type": race_type,
        "meeting": merged_meeting,
    }


@app.get("/api/predict")
def api_predict(
    track: str,
    race_number: int,
    country: str = Query("Australia"),
    race_type: str = Query("Horse"),
    enrich: bool = Query(True),
):
    tab_meeting = _get_tab_meeting_cached(
        track=track,
        country=country,
        race_type=race_type,
    )

    if not tab_meeting or not tab_meeting.get("races"):
        return {
            "success": False,
            "message": "Meeting not found.",
        }

    if enrich:
        ra_data = get_racing_australia_enrichment(
            meeting=tab_meeting,
            track=track,
        )

        meeting = _merge_tab_and_ra_meeting(
            tab_meeting=tab_meeting,
            ra_data=ra_data,
        )
    else:
        meeting = tab_meeting

    selected_race = None

    for race in meeting.get("races", []):
        if race.get("race_number") == race_number:
            selected_race = race
            break

    if not selected_race:
        return {
            "success": False,
            "message": "Race not found.",
        }

    scratchings = selected_race.get("scratchings") or []
    active_runner_count = selected_race.get("active_runner_count")

    if active_runner_count is None:
        active_runner_count = max(
            0,
            (selected_race.get("runner_count") or 0) - len(scratchings),
        )

    confidence_base = _calculate_confidence(
        meeting=meeting,
        selected_race=selected_race,
        scratchings=scratchings,
    )

    ranked_predictions = _rank_basic_predictions(
        selected_race=selected_race,
        confidence_base=confidence_base,
    )

    meeting_multis = _build_meeting_multis(meeting)

    track_condition = (
        selected_race.get("track_condition")
        or meeting.get("track_condition")
    )

    weather = (
        selected_race.get("weather")
        or meeting.get("weather")
    )

    runners = selected_race.get("runners") or []

    return {
        "success": True,
        "provider": (
            "TAB Web + Racing Australia"
            if runners
            else "TAB Web"
        ),
        "prediction_type": (
            "Runner Enriched Prototype"
            if runners
            else "Dynamic Prototype"
        ),
        "country": meeting.get("country"),
        "state": meeting.get("state"),
        "race_type": race_type,
        "track": meeting.get("meeting_name"),
        "venue_code": meeting.get("venue_code"),
        "meeting_date": meeting.get("date"),
        "timezone": meeting.get("timezone"),
        "race_number": selected_race.get("race_number"),
        "race_name": selected_race.get("race_name"),
        "race_time": selected_race.get("race_time"),
        "race_distance": selected_race.get("race_distance"),
        "track_condition": track_condition,
        "weather": weather,
        "race_status": selected_race.get("race_status"),
        "runner_count": selected_race.get("runner_count"),
        "active_runner_count": active_runner_count,
        "runners": runners,
        "scratchings": scratchings,
        "scratched_runner_count": len(scratchings),
        "prediction_summary": {
            "meeting_strength": "Moderate",
            "confidence_score": confidence_base,
            "track_bias": (
                "Wet Track Influence"
                if (
                    "SOFT" in ((track_condition or "").upper())
                    or "HVY" in ((track_condition or "").upper())
                    or "HEAVY" in ((track_condition or "").upper())
                )
                else "Neutral"
            ),
            "scratching_impact": (
                "High"
                if len(scratchings) >= 5
                else "Moderate"
                if len(scratchings) >= 2
                else "Low"
            ),
            "runner_enrichment": (
                "Active"
                if runners
                else "Pending Racing Australia parser connection"
            ),
            "scoring_model": "Form + track + weight + field position. Jockey/trainer excluded.",
        },
        "predictions": {
            **ranked_predictions,
            **meeting_multis,
        },
        "source": {
            "meetings": "TAB Web",
            "race_times": "TAB Web",
            "scratchings": "TAB Web",
            "weather": "TAB Web",
            "track_condition": "TAB Web",
            "runners": (
                "Racing Australia"
                if runners
                else "Racing Australia pending"
            ),
            "form": (
                "Racing Australia"
                if runners
                else "Racing Australia pending"
            ),
        },
    }


# ---------------------------------------------------------------------
# Punting Form Results / Accuracy helpers (RRT Predictor v2.23.1)
# ---------------------------------------------------------------------

def _normalise_runner_name(value: Any) -> str:
    return (
        str(value or "")
        .upper()
        .replace(".", "")
        .replace("'", "")
        .replace("’", "")
        .replace("-", " ")
        .strip()
    )


def _normalise_api_date(value: Any) -> Optional[str]:
    text = str(value or "").strip()

    if not text:
        return None

    if "T" in text:
        return text.split("T")[0]

    return text[:10]


def _get_punting_form_results(meeting_id: int) -> Dict[str, Any]:
    return make_request(
        "/v2/form/results",
        {
            "meetingId": meeting_id,
        },
    )


def _simplify_punting_form_results(api_response: Dict[str, Any]) -> Dict[str, Any]:
    payload = api_response.get("payLoad") or []
    meeting = payload[0] if payload else {}

    races = []

    for race in meeting.get("raceResults") or []:
        runners = []

        for runner in race.get("runners") or []:
            runners.append(
                {
                    "position": runner.get("position"),
                    "margin": runner.get("margin"),
                    "tab_number": runner.get("tabNo"),
                    "runner": runner.get("runner"),
                    "runner_id": runner.get("runnerId"),
                    "trainer": runner.get("trainer"),
                    "trainer_id": runner.get("trainerId"),
                    "jockey": runner.get("jockey"),
                    "jockey_id": runner.get("jockeyId"),
                    "barrier": runner.get("barrier"),
                    "weight": runner.get("weight"),
                    "price": runner.get("price"),
                                        "flucs": runner.get("flucs"),
                    "gear_changes": runner.get("gearChanges"),
                    "raw": runner,
                }
            )

        runners.sort(
            key=lambda item: (
                item.get("position") is None,
                item.get("position") or 999,
            )
        )

        winner = next(
            (runner for runner in runners if runner.get("position") == 1),
            None,
        )

        placegetters = [
            runner for runner in runners
            if runner.get("position") in [1, 2, 3]
        ]

        races.append(
            {
                "race_id": race.get("raceId"),
                "race_number": race.get("raceNumber"),
                "distance_m": race.get("distance"),
                "race_class": race.get("raceClass"),
                "track_condition": race.get("trackConditionLabel"),
                "track_condition_number": race.get("trackConditionNumber"),
                "official_race_time": race.get("officialRaceTimeString"),
                "winner": winner,
                "placegetters": placegetters,
                "runners": runners,
                "raw": race,
            }
        )

    races.sort(
        key=lambda race: (
            race.get("race_number") is None,
            race.get("race_number") or 999,
        )
    )

    return {
        "success": api_response.get("statusCode") == 200,
        "provider": "Punting Form",
        "source": "Punting Form API - Results",
        "meeting_id": meeting.get("meetingId"),
        "track": meeting.get("track"),
        "track_id": meeting.get("trackId"),
        "meeting_date": _normalise_api_date(meeting.get("meetingDate")),
        "results_updated": meeting.get("resultsUpdated"),
        "race_count": len(races),
        "races": races,
        "raw_status_code": api_response.get("statusCode"),
        "raw_error": api_response.get("error"),
        "time_stamp": api_response.get("timeStamp"),
        "process_time": api_response.get("processTime"),
    }


def _save_prediction_snapshot(
    meeting_id: int,
    prediction_response: Dict[str, Any],
) -> Dict[str, Any]:
    snapshot = {
        "meeting_id": meeting_id,
        "saved_at": datetime.utcnow().isoformat() + "Z",
        "provider": prediction_response.get("provider"),
        "source": prediction_response.get("source"),
        "prediction_type": prediction_response.get("prediction_type"),
        "model_version": prediction_response.get("model_version") or MODEL_VERSION,
        "active_weight_set_version": prediction_response.get("active_weight_set_version"),
        "meeting_date": prediction_response.get("meeting_date"),
        "track": prediction_response.get("track"),
        "track_condition": prediction_response.get("track_condition"),
        "weather": prediction_response.get("weather"),
        "eligible_race_count": prediction_response.get("eligible_race_count"),
        "runner_count": prediction_response.get("runner_count"),
        "prediction_summary": prediction_response.get("prediction_summary"),
        "predictions": _compact_public_prediction_value(prediction_response.get("predictions") or {}),
        "factor_capture": prediction_response.get("factor_capture") or {},
    }

    PREDICTION_HISTORY[str(meeting_id)] = snapshot

    postgres_save_result = save_prediction_snapshot_to_postgres(snapshot)
    factor_save_result = save_runner_factor_snapshots_to_postgres(snapshot)

    snapshot["postgres_history"] = postgres_save_result
    snapshot["factor_capture_history"] = factor_save_result

    return snapshot


def _get_runner_result(
    results_by_race: Dict[str, Dict[str, Any]],
    race_number: Any,
    runner_name: Any,
    tab_number: Any = None,
) -> Optional[Dict[str, Any]]:
    race = results_by_race.get(str(race_number or "").strip())

    if not race:
        return None

    normalised_name = _normalise_runner_name(runner_name)
    normalised_tab = str(tab_number or "").strip()

    for runner in race.get("runners") or []:
        if normalised_tab and str(runner.get("tab_number") or "").strip() == normalised_tab:
            return runner

    for runner in race.get("runners") or []:
        if _normalise_runner_name(runner.get("runner")) == normalised_name:
            return runner

    return None


def _score_prediction_list(
    selections: List[Dict[str, Any]],
    results_by_race: Dict[str, Dict[str, Any]],
    place_positions: List[int],
) -> Dict[str, Any]:
    evaluated = []
    hits = 0

    for selection in selections:
        race_number = selection.get("race_number")
        runner_name = selection.get("runner") or selection.get("horse_name")
        tab_number = selection.get("number")

        result = _get_runner_result(
            results_by_race=results_by_race,
            race_number=race_number,
            runner_name=runner_name,
            tab_number=tab_number,
        )

        actual_position = result.get("position") if result else None
        hit = actual_position in place_positions if actual_position is not None else False

        if hit:
            hits += 1

        evaluated.append(
            {
                "race_number": race_number,
                "selection": runner_name,
                "tab_number": tab_number,
                "actual_position": actual_position,
                "actual_price": result.get("price") if result else None,
                "hit": hit,
                "matched": bool(result),
            }
        )

    total = len(evaluated)

    return {
        "hits": hits,
        "total": total,
        "strike_rate": round((hits / total) * 100, 1) if total else 0,
        "selections": evaluated,
    }


def _score_multi(
    multi: Dict[str, Any],
    results_by_race: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    legs = multi.get("legs") or []
    evaluated_legs = []
    successful_legs = 0

    for leg in legs:
        race_number = leg.get("race_number")
        selections = leg.get("selections") or []

        leg_hit = False
        evaluated_selections = []

        for selection in selections:
            runner_name = selection.get("runner") or selection.get("horse_name")
            tab_number = selection.get("number")

            result = _get_runner_result(
                results_by_race=results_by_race,
                race_number=race_number,
                runner_name=runner_name,
                tab_number=tab_number,
            )

            actual_position = result.get("position") if result else None
            hit = actual_position == 1 if actual_position is not None else False

            if hit:
                leg_hit = True

            evaluated_selections.append(
                {
                    "selection": runner_name,
                    "tab_number": tab_number,
                    "actual_position": actual_position,
                    "actual_price": result.get("price") if result else None,
                    "winner": hit,
                    "matched": bool(result),
                }
            )

        if leg_hit:
            successful_legs += 1

        evaluated_legs.append(
            {
                "race_number": race_number,
                "race_name": leg.get("race_name"),
                "race_title": leg.get("race_title"),
                "leg_hit": leg_hit,
                "selections": evaluated_selections,
            }
        )

    total = len(evaluated_legs)

    return {
        "success": total > 0 and successful_legs == total,
        "successful_legs": successful_legs,
        "total_legs": total,
        "strike_rate": round((successful_legs / total) * 100, 1) if total else 0,
        "legs": evaluated_legs,
    }


def _flatten_pf_ai_ranked_predictions(
    prediction_snapshot: Dict[str, Any],
) -> List[Dict[str, Any]]:
    predictions = prediction_snapshot.get("predictions") or {}
    all_selections = []

    for category_key in [
        "top_4_win_bets",
        "top_4_each_way_bets",
        "top_4_roughies",
    ]:
        for runner in predictions.get(category_key) or []:
            pf_ai = runner.get("pf_ai") or {}
            pf_rank = pf_ai.get("pf_ai_rank")

            if pf_rank is None:
                continue

            all_selections.append(
                {
                    **runner,
                    "category": category_key,
                    "pf_ai_rank": pf_rank,
                }
            )

    return sorted(
        all_selections,
        key=lambda item: (
            item.get("pf_ai_rank") is None,
            item.get("pf_ai_rank") or 999,
        )
    )


def _score_box_trifecta(trifecta: Dict[str, Any], results_by_race: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    race_number = trifecta.get("race_number")
    selections = trifecta.get("selections") or []
    race = results_by_race.get(str(race_number or "").strip()) or {}
    selected_keys = set()
    for selection in selections:
        tab = str(selection.get("number") or selection.get("tab_number") or "").strip()
        name = _normalise_runner_name(selection.get("runner") or selection.get("horse_name"))
        if tab: selected_keys.add(f"TAB:{tab}")
        if name: selected_keys.add(f"NAME:{name}")
    top3 = sorted([r for r in (race.get("runners") or []) if r.get("position") in [1,2,3]], key=lambda r: r.get("position") or 99)
    matched = []
    for runner in top3:
        tab = str(runner.get("tab_number") or "").strip()
        name = _normalise_runner_name(runner.get("runner"))
        matched.append(bool((tab and f"TAB:{tab}" in selected_keys) or (name and f"NAME:{name}" in selected_keys)))
    hit = len(top3) == 3 and all(matched)
    return {"hit":hit,"hits":1 if hit else 0,"total":1 if race_number and selections else 0,"strike_rate":100.0 if hit else 0.0,"race_number":race_number,"box_runner_count":len(selections),"first_three_covered":hit,"result_top3":[{"position":r.get("position"),"runner":r.get("runner"),"tab_number":r.get("tab_number")} for r in top3]}


def _compare_prediction_to_results(
    prediction_snapshot: Dict[str, Any],
    results: Dict[str, Any],
) -> Dict[str, Any]:
    predictions = prediction_snapshot.get("predictions") or {}
    races = results.get("races") or []

    results_by_race = {
        str(race.get("race_number") or "").strip(): race
        for race in races
    }

    top_win = _score_prediction_list(
        selections=predictions.get("top_4_win_bets") or [],
        results_by_race=results_by_race,
        place_positions=[1],
    )

    top_each_way = _score_prediction_list(
        selections=predictions.get("top_4_each_way_bets") or [],
        results_by_race=results_by_race,
        place_positions=[1, 2, 3],
    )

    roughies = _score_prediction_list(
        selections=predictions.get("top_4_roughies") or [],
        results_by_race=results_by_race,
        place_positions=[1, 2, 3],
    )

    trifecta_result = _score_box_trifecta(
        trifecta=predictions.get("best_box_trifecta_prediction") or {},
        results_by_race=results_by_race,
    )

    double_result = _score_multi(
        multi=predictions.get("best_double") or {},
        results_by_race=results_by_race,
    )

    quaddie_result = _score_multi(
        multi=predictions.get("best_quaddie") or {},
        results_by_race=results_by_race,
    )

    pf_ai_ranked = _flatten_pf_ai_ranked_predictions(prediction_snapshot)

    pf_ai_top_4 = _score_prediction_list(
        selections=pf_ai_ranked[:4],
        results_by_race=results_by_race,
        place_positions=[1],
    )

    weighted_components = [
        (top_win.get("strike_rate", 0), 0.35),
        (top_each_way.get("strike_rate", 0), 0.25),
        (roughies.get("strike_rate", 0), 0.15),
        (double_result.get("strike_rate", 0), 0.15),
        (quaddie_result.get("strike_rate", 0), 0.10),
    ]

    overall_accuracy = round(
        sum(score * weight for score, weight in weighted_components),
        1,
    )

    return {
        "success": True,
        "provider": "Punting Form",
        "source": "RRT Predictor v2.23.1 Single-Factor Historical Simulation Suite",
        "meeting_id": prediction_snapshot.get("meeting_id"),
        "track": results.get("track") or prediction_snapshot.get("track"),
        "meeting_date": results.get("meeting_date") or prediction_snapshot.get("meeting_date"),
        "results_updated": results.get("results_updated"),
        "prediction_saved_at": prediction_snapshot.get("saved_at"),
        "model_version": prediction_snapshot.get("model_version"),
        "prediction_type": prediction_snapshot.get("prediction_type"),
        "accuracy": {
            "top_4_win": top_win,
            "top_4_each_way": top_each_way,
            "top_4_roughies": roughies,
            "best_double": double_result,
            "best_quaddie": quaddie_result,
            "best_box_trifecta": trifecta_result,
            "overall_accuracy": overall_accuracy,
        },
        "pf_ai_comparison": {
            "status": "Monitoring only",
            "note": "PF AI ranks are compared where available but are not used in RRT scoring.",
            "pf_ai_top_4_win": pf_ai_top_4,
        },
        "results_summary": {
            "race_count": len(races),
            "winners": [
                {
                    "race_number": race.get("race_number"),
                    "runner": (race.get("winner") or {}).get("runner"),
                    "tab_number": (race.get("winner") or {}).get("tab_number"),
                    "price": (race.get("winner") or {}).get("price"),
                }
                for race in races
            ],
        },
    }





# ---------------------------------------------------------------------
# Trifecta result audit / backfill - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

def _trifecta_result_history_summary() -> Dict[str, Any]:
    """
    Report persisted meeting-level five-runner box Trifecta history.
    This is reporting/audit only and does not alter prediction scoring.
    """
    try:
        summary = fetch_one(
            """
            SELECT
                COUNT(*) FILTER (WHERE trifecta_strike_rate IS NOT NULL) AS scored_meetings,
                COUNT(*) FILTER (WHERE trifecta_strike_rate = 100) AS hit_meetings,
                COUNT(*) FILTER (WHERE trifecta_strike_rate = 0) AS miss_meetings,
                COUNT(*) FILTER (WHERE trifecta_strike_rate IS NULL) AS pending_history_meetings,
                ROUND(AVG(trifecta_strike_rate), 2) AS avg_trifecta_strike_rate,
                MIN(meeting_date) FILTER (WHERE trifecta_strike_rate IS NOT NULL) AS first_scored_date,
                MAX(meeting_date) FILTER (WHERE trifecta_strike_rate IS NOT NULL) AS latest_scored_date
            FROM rrt_performance_snapshots;
            """
        ) or {}

        eligible_missing = fetch_one(
            """
            SELECT COUNT(*) AS count
            FROM rrt_performance_snapshots perf
            JOIN rrt_prediction_snapshots pred
              ON pred.meeting_id = perf.meeting_id
             AND pred.model_version = perf.model_version
            JOIN rrt_results_snapshots res
              ON res.meeting_id = perf.meeting_id
            WHERE perf.trifecta_strike_rate IS NULL
              AND COALESCE(
                    pred.prediction_json->'predictions'
                        ->'best_box_trifecta_prediction'->>'status',
                    ''
                  ) = 'Active'
              AND jsonb_array_length(
                    COALESCE(
                        pred.prediction_json->'predictions'
                            ->'best_box_trifecta_prediction'->'selections',
                        '[]'::jsonb
                    )
                  ) >= 5;
            """
        ) or {}

        return {
            "success": True,
            "trifecta_version": "2.23.1",
            "analysis": "meeting_level_box_trifecta_history",
            "summary": summary,
            "eligible_missing_history": int(eligible_missing.get("count") or 0),
            "definition": (
                "A hit requires the official first, second and third finishers "
                "to all be contained in the selected five-runner box, in any order."
            ),
            "production_model_changed": False,
        }
    except Exception as error:
        return {
            "success": False,
            "trifecta_version": "2.23.1",
            "analysis": "meeting_level_box_trifecta_history",
            "error": str(error),
        }


def _backfill_trifecta_result_history(limit: int = 100) -> Dict[str, Any]:
    """
    Populate missing v2.23.1 meeting-level Trifecta outcomes from already-saved
    prediction and result snapshots. No external API call is made.

    Existing non-null Trifecta history is never overwritten.
    """
    try:
        safe_limit = max(1, min(int(limit), 500))
        rows = fetch_all(
            """
            SELECT
                perf.id AS performance_id,
                perf.meeting_id,
                perf.model_version,
                perf.meeting_date,
                perf.performance_json,
                pred.prediction_json,
                res.result_json
            FROM rrt_performance_snapshots perf
            JOIN rrt_prediction_snapshots pred
              ON pred.meeting_id = perf.meeting_id
             AND pred.model_version = perf.model_version
            JOIN rrt_results_snapshots res
              ON res.meeting_id = perf.meeting_id
            WHERE perf.trifecta_strike_rate IS NULL
              AND COALESCE(
                    pred.prediction_json->'predictions'
                        ->'best_box_trifecta_prediction'->>'status',
                    ''
                  ) = 'Active'
              AND jsonb_array_length(
                    COALESCE(
                        pred.prediction_json->'predictions'
                            ->'best_box_trifecta_prediction'->'selections',
                        '[]'::jsonb
                    )
                  ) >= 5
            ORDER BY perf.meeting_date DESC NULLS LAST, perf.id DESC
            LIMIT %s;
            """,
            (safe_limit,),
        )

        processed = 0
        hits = 0
        misses = 0
        skipped_no_complete_top3 = 0
        details: List[Dict[str, Any]] = []

        for row in rows:
            prediction_snapshot = row.get("prediction_json") or {}
            results_snapshot = row.get("result_json") or {}
            performance_json = row.get("performance_json") or {}

            if isinstance(prediction_snapshot, str):
                prediction_snapshot = json.loads(prediction_snapshot)
            if isinstance(results_snapshot, str):
                results_snapshot = json.loads(results_snapshot)
            if isinstance(performance_json, str):
                performance_json = json.loads(performance_json)

            predictions = prediction_snapshot.get("predictions") or {}
            trifecta_prediction = (
                predictions.get("best_box_trifecta_prediction") or {}
            )
            results_by_race = {
                str(race.get("race_number") or "").strip(): race
                for race in (results_snapshot.get("races") or [])
            }

            trifecta_result = _score_box_trifecta(
                trifecta=trifecta_prediction,
                results_by_race=results_by_race,
            )

            # Do not record a miss unless the official top three are actually
            # available for the selected race.
            if len(trifecta_result.get("result_top3") or []) != 3:
                skipped_no_complete_top3 += 1
                continue

            strike_rate = 100.0 if trifecta_result.get("hit") else 0.0

            accuracy = performance_json.get("accuracy") or {}
            accuracy["best_box_trifecta"] = trifecta_result
            performance_json["accuracy"] = accuracy

            execute_sql(
                """
                UPDATE rrt_performance_snapshots
                SET
                    trifecta_strike_rate = %s,
                    performance_json = %s::jsonb,
                    created_at = NOW()
                WHERE id = %s
                  AND trifecta_strike_rate IS NULL;
                """,
                (
                    strike_rate,
                    json.dumps(performance_json, default=str),
                    row.get("performance_id"),
                ),
            )

            processed += 1
            hits += 1 if strike_rate == 100.0 else 0
            misses += 1 if strike_rate == 0.0 else 0
            details.append(
                {
                    "meeting_id": row.get("meeting_id"),
                    "meeting_date": row.get("meeting_date"),
                    "model_version": row.get("model_version"),
                    "race_number": trifecta_result.get("race_number"),
                    "hit": bool(trifecta_result.get("hit")),
                    "strike_rate": strike_rate,
                    "box_runner_count": trifecta_result.get("box_runner_count"),
                    "result_top3": trifecta_result.get("result_top3"),
                }
            )

        return {
            "success": True,
            "trifecta_version": "2.23.1",
            "backfill": "saved_prediction_and_result_snapshots_only",
            "requested_limit": safe_limit,
            "eligible_rows_selected": len(rows),
            "meetings_updated": processed,
            "hits": hits,
            "misses": misses,
            "skipped_no_complete_top3": skipped_no_complete_top3,
            "details": details,
            "summary_after": _trifecta_result_history_summary(),
            "production_model_changed": False,
        }
    except Exception as error:
        return {
            "success": False,
            "trifecta_version": "2.23.1",
            "backfill": "saved_prediction_and_result_snapshots_only",
            "error": str(error),
        }



# ---------------------------------------------------------------------
# Automatic Results Processor - RRT Predictor v2.23.1
# ---------------------------------------------------------------------

def _process_single_meeting_results(
    meeting_id: int,
    model_version: Optional[str] = None,
    factor_only: bool = False,
) -> Dict[str, Any]:
    prediction_snapshot = None if factor_only else PREDICTION_HISTORY.get(str(meeting_id))
    prediction_source = "memory"

    if factor_only:
        prediction_snapshot = {"meeting_id": meeting_id, "model_version": model_version}
        prediction_source = "factor_only"
    elif not prediction_snapshot or prediction_snapshot.get("model_version") != model_version:
        requested_model_version = str(model_version or "2.23.1")
        postgres_prediction = load_prediction_snapshot_from_postgres(
            meeting_id=meeting_id,
            model_version=requested_model_version,
        )

        if not postgres_prediction.get("success"):
            return {
                "success": False,
                "provider": "RRT Predictor",
                "source": "RRT Predictor v2.23.1 Automatic Results Processor",
                "meeting_id": meeting_id,
                "status": "prediction_missing",
                "message": "No stored prediction found in memory or PostgreSQL.",
                "postgres_prediction_lookup": postgres_prediction,
            }

        prediction_snapshot = postgres_prediction.get("snapshot") or {}
        prediction_source = "postgres"
        PREDICTION_HISTORY[str(meeting_id)] = prediction_snapshot

    raw_results = _get_punting_form_results(meeting_id=meeting_id)
    simplified_results = _simplify_punting_form_results(raw_results)

    if not simplified_results.get("success"):
        return {
            "success": False,
            "provider": "Punting Form",
            "source": "Punting Form API - Results",
            "meeting_id": meeting_id,
            "status": "results_not_ready",
            "message": "Results API did not return a successful response.",
            "results": simplified_results,
        }

    races = simplified_results.get("races") or []
    completed_races = [
        race for race in races
        if (race.get("winner") or {}).get("runner")
    ]

    if not completed_races:
        return {
            "success": False,
            "provider": "Punting Form",
            "source": "Punting Form API - Results",
            "meeting_id": meeting_id,
            "status": "results_not_complete",
            "message": "Results were returned but no completed winner data was available yet.",
            "race_count": len(races),
        }

    if str(simplified_results.get("meeting_id")) != str(meeting_id):
        return {"success":False,"status":"meeting_id_mismatch"}
    # Record partial selected-race observations even if an unrelated race has
    # not completed; original processor completeness gate remains untouched.
    try:
        place_observation=record_place_result_observation(simplified_results)
        if not place_observation.get("success"):
            print(f"RRT_PLACE_SPREAD_RESULT_CAPTURE_FAILED {place_observation.get('error')}",flush=True)
    except Exception as error:
        print(f"RRT_PLACE_SPREAD_RESULT_CAPTURE_FAILED {type(error).__name__}",flush=True)
    expected = fetch_all("""SELECT DISTINCT race_number FROM rrt_runner_factor_snapshots
        WHERE meeting_id=%s AND model_version=%s""", (meeting_id,model_version))
    expected_races = {str(r["race_number"]) for r in expected if r.get("race_number") is not None}
    completed_numbers = {str(r.get("race_number")) for r in completed_races}
    if expected_races - completed_numbers or len(completed_races) != len(races) or (not factor_only and int(prediction_snapshot.get("eligible_race_count") or 0) > len(completed_races)):
        return {"success":False,"status":"results_not_complete","message":"Awaiting all captured races."}

    results_postgres_save = save_results_snapshot_to_postgres(simplified_results)
    speed_rating_update = save_speed_ratings_from_results(simplified_results)
    factor_result_update = update_runner_factor_results_from_results(
        prediction_snapshot=prediction_snapshot,
        results_snapshot=simplified_results,
    )

    if not all(x.get("success") for x in (results_postgres_save,speed_rating_update,factor_result_update)):
        return {"success":False,"status":"database_save_failed","message":"Results, speed or factor persistence failed."}
    if factor_only:
        if not factor_result_update.get("updated_count"):
            return {"success":False,"status":"factor_match_missing"}
        return {"success":True,"prediction_snapshot_source":"factor_only","factor_results_updated":factor_result_update}

    performance_response = _compare_prediction_to_results(
        prediction_snapshot=prediction_snapshot,
        results=simplified_results,
    )

    if performance_response.get("success"):
        performance_response["prediction_snapshot_source"] = prediction_source
        performance_response["automatic_results_processor"] = True
        performance_response["postgres_history"] = {
            "results_saved": results_postgres_save,
            "factor_results_updated": factor_result_update,
            "speed_ratings_updated": speed_rating_update,
            "performance_saved": save_performance_snapshot_to_postgres(
                performance_response
            ),
        }

    if performance_response.get("success") and not performance_response["postgres_history"]["performance_saved"].get("success"):
        return {"success":False,"status":"performance_save_failed"}

    return performance_response


def run_results_processor_once(
    limit: int = AUTO_RESULTS_PROCESSOR_LIMIT,
) -> Dict[str, Any]:
    pending_response = get_pending_prediction_snapshots_for_results(limit=limit)

    if not pending_response.get("success"):
        return {
            "success": False,
            "provider": "RRT Predictor",
            "processor_version": "2.23.1",
            "message": "Unable to load pending predictions.",
            "pending_response": pending_response,
        }

    processed = []
    skipped = []
    failed = []

    for item in pending_response.get("pending_predictions") or []:
        meeting_id = item.get("meeting_id")

        if not meeting_id:
            skipped.append({
                "status": "missing_meeting_id",
                "item": item,
            })
            continue

        try:
            result = _process_single_meeting_results(
                meeting_id=int(meeting_id),
                model_version=item.get("model_version"),
                factor_only=bool(item.get("factor_only")),
            )
        except Exception as error:
            record_results_retry(meeting_id,item.get("model_version"),"meeting_processing_error")
            failed.append({
                "meeting_id": meeting_id,
                "track": item.get("track"),
                "meeting_date": item.get("meeting_date"),
                "status": "meeting_processing_error",
                "message": "Meeting processing failed; remaining pending meetings will continue.",
                "error": str(error),
            })
            continue

        if result.get("success"):
            if item.get("factor_only"):
                record_results_retry(meeting_id,item.get("model_version"),"factor_recovered")
            processed.append({
                "meeting_id": meeting_id,
                "track": result.get("track") or item.get("track"),
                "meeting_date": result.get("meeting_date") or item.get("meeting_date"),
                "overall_accuracy": (result.get("accuracy") or {}).get("overall_accuracy"),
                "prediction_snapshot_source": result.get("prediction_snapshot_source"),
            })
        else:
            status = result.get("status") or "failed"
            record_results_retry(meeting_id,item.get("model_version"),status)

            if status in ["results_not_ready", "results_not_complete", "prediction_missing"]:
                skipped.append({
                    "meeting_id": meeting_id,
                    "track": item.get("track"),
                    "meeting_date": item.get("meeting_date"),
                    "status": status,
                    "message": result.get("message"),
                })
            else:
                failed.append({
                    "meeting_id": meeting_id,
                    "track": item.get("track"),
                    "meeting_date": item.get("meeting_date"),
                    "status": status,
                    "message": result.get("message"),
                    "error": result.get("error"),
                })

    summary = get_results_processor_summary()

    return {
        "success": True,
        "provider": "RRT Predictor",
        "processor_version": "2.23.1",
        "run_at": datetime.utcnow().isoformat() + "Z",
        "limit": limit,
        "pending_count": pending_response.get("pending_count"),
        "processed_count": len(processed),
        "skipped_count": len(skipped),
        "failed_count": len(failed),
        "processed": processed,
        "skipped": skipped,
        "failed": failed,
        "processor_summary": summary,
    }


def _run_autonomous_control_if_due(results_run: Dict[str, Any]) -> Dict[str, Any]:
    """Run adaptive learning and Promotion Controller after new completed results.

    The process is throttled to avoid unnecessary CPU load. Whether an approved
    candidate can alter production weights remains controlled exclusively by
    RRT_PROMOTION_MODE in promotion_engine.py: shadow evaluates only; live may
    promote only after every configured safety gate passes.
    """
    if not AUTO_ADAPTIVE_CONTROL_ENABLED:
        return {"success": True, "status": "disabled"}

    processed_count = int(results_run.get("processed_count") or 0)
    if processed_count <= 0:
        return {"success": True, "status": "no_new_completed_meetings"}

    now_monotonic = time.monotonic()
    last_started = float(AUTO_ADAPTIVE_CONTROL_STATE.get("last_started_monotonic") or 0.0)
    if last_started and (now_monotonic - last_started) < AUTO_ADAPTIVE_CONTROL_MIN_INTERVAL_SECONDS:
        return {
            "success": True,
            "status": "throttled",
            "seconds_until_next_cycle": max(
                0,
                int(AUTO_ADAPTIVE_CONTROL_MIN_INTERVAL_SECONDS - (now_monotonic - last_started)),
            ),
        }

    AUTO_ADAPTIVE_CONTROL_STATE["last_started_monotonic"] = now_monotonic
    AUTO_ADAPTIVE_CONTROL_STATE["last_run_at"] = datetime.utcnow().isoformat() + "Z"

    try:
        learning = run_adaptive_learning_cycle(
            cycle_name="v2.23.1 autonomous adaptive learning cycle",
            save_result=True,
        )
        cycle_id = learning.get("cycle_id")
        if not learning.get("success"):
            result = {
                "success": False,
                "status": "learning_failed",
                "learning": learning,
            }
            AUTO_ADAPTIVE_CONTROL_STATE["last_result"] = result
            AUTO_ADAPTIVE_CONTROL_STATE["last_error"] = learning.get("error") or learning.get("message")
            return result

        promotion = run_promotion_cycle(
            cycle_id=cycle_id,
            candidate_name="v2.23.1 autonomous adaptive promotion candidate",
            save_result=True,
        )
        gate = promotion.get("promotion_gate") or {}
        result = {
            "success": bool(promotion.get("success")),
            "status": "completed",
            "processed_meetings_trigger": processed_count,
            "cycle_id": cycle_id,
            "candidate_id": promotion.get("candidate_id"),
            "decision": gate.get("decision"),
            "promotion_mode": promotion.get("promotion_mode"),
            "production_weights_changed": promotion.get("production_weights_changed"),
            "learning": learning,
            "promotion": promotion,
        }
        AUTO_ADAPTIVE_CONTROL_STATE["last_learning_cycle_id"] = cycle_id
        AUTO_ADAPTIVE_CONTROL_STATE["last_candidate_id"] = promotion.get("candidate_id")
        AUTO_ADAPTIVE_CONTROL_STATE["last_decision"] = gate.get("decision")
        AUTO_ADAPTIVE_CONTROL_STATE["last_result"] = result
        AUTO_ADAPTIVE_CONTROL_STATE["last_error"] = None if promotion.get("success") else promotion.get("error")
        return result
    except Exception as error:
        AUTO_ADAPTIVE_CONTROL_STATE["last_error"] = str(error)
        result = {"success": False, "status": "error", "error": str(error)}
        AUTO_ADAPTIVE_CONTROL_STATE["last_result"] = result
        return result


async def _results_processor_loop() -> None:
    await asyncio.sleep(20)

    while True:
        try:
            AUTO_RESULTS_PROCESSOR_STATE["running"] = True
            result = await asyncio.to_thread(
                run_results_processor_once,
                limit=AUTO_RESULTS_PROCESSOR_LIMIT,
            )
            AUTO_RESULTS_PROCESSOR_STATE["last_run_at"] = datetime.utcnow().isoformat() + "Z"
            AUTO_RESULTS_PROCESSOR_STATE["last_result"] = result
            AUTO_RESULTS_PROCESSOR_STATE["last_error"] = None

            if AUTO_ADAPTIVE_CONTROL_ENABLED and int(result.get("processed_count") or 0) > 0:
                await asyncio.to_thread(
                    _run_autonomous_control_if_due,
                    result,
                )
        except Exception as error:
            AUTO_RESULTS_PROCESSOR_STATE["last_run_at"] = datetime.utcnow().isoformat() + "Z"
            AUTO_RESULTS_PROCESSOR_STATE["last_error"] = str(error)
        finally:
            AUTO_RESULTS_PROCESSOR_STATE["running"] = False

        await asyncio.sleep(AUTO_RESULTS_PROCESSOR_INTERVAL_SECONDS)



@app.get("/api/trifecta/summary")
def api_trifecta_summary():
    return _trifecta_result_history_summary()


@app.get("/api/trifecta/backfill")
def api_trifecta_backfill(
    limit: int = Query(100, ge=1, le=500),
):
    return _backfill_trifecta_result_history(limit=limit)



@app.on_event("startup")
async def startup_results_processor():
    # This transaction activates the user-approved Configuration D once. A
    # failed precondition leaves the DB untouched; predictions fail closed.
    try:
        correction = await asyncio.to_thread(apply_initial_weight_correction)
        WEIGHT_CORRECTION_STATE.update({"ready":True,"status":"ready"})
        print(f"RRT_WEIGHT_CORRECTION {correction}", flush=True)
    except Exception as error:
        WEIGHT_CORRECTION_STATE.update({"ready":False,"status":"blocked"})
        safe_message=str(error) if isinstance(error,(ValueError,RuntimeError)) else type(error).__name__
        print(f"RRT_WEIGHT_CORRECTION_BLOCKED {safe_message}", flush=True)
    try:
        spread_schema = await asyncio.to_thread(init_place_spread_schema)
        PLACE_SPREAD_SCHEMA_STATE.update({"ready":bool(spread_schema.get("success")),
            "status":"ready" if spread_schema.get("success") else "blocked"})
        print(f"RRT_PLACE_SPREAD_SCHEMA {spread_schema}", flush=True)
    except Exception as error:
        PLACE_SPREAD_SCHEMA_STATE.update({"ready":False,"status":"blocked"})
        print(f"RRT_PLACE_SPREAD_SCHEMA_BLOCKED {type(error).__name__}",flush=True)
    if AUTO_RESULTS_PROCESSOR_ENABLED:
        asyncio.create_task(_results_processor_loop())


@app.get("/api/results-processor/status")
def api_results_processor_status():
    return {
        "success": True,
        "provider": "RRT Predictor",
        "processor_version": "2.23.1",
        "state": AUTO_RESULTS_PROCESSOR_STATE,
        "adaptive_control": AUTO_ADAPTIVE_CONTROL_STATE,
        "promotion_status": get_promotion_status(),
        "database_summary": get_results_processor_summary(),
    }


@app.get("/api/results-processor/run")
def api_results_processor_run(
    limit: int = Query(AUTO_RESULTS_PROCESSOR_LIMIT),
):
    result = run_results_processor_once(limit=limit)
    AUTO_RESULTS_PROCESSOR_STATE["last_run_at"] = datetime.utcnow().isoformat() + "Z"
    AUTO_RESULTS_PROCESSOR_STATE["last_result"] = result
    AUTO_RESULTS_PROCESSOR_STATE["last_error"] = None if result.get("success") else result.get("message")
    return result


# ---------------------------------------------------------------------
# v2.24.0 internal synthetic Place-only paper simulation (read-only endpoints)
# ---------------------------------------------------------------------
@app.get("/api/bet-spreads/status")
def api_place_spread_status():
    return place_spread_report()


@app.get("/api/bet-spreads/report")
def api_place_spread_report():
    return place_spread_report()


@app.get("/api/bet-spreads/meeting")
def api_place_spread_meeting(meeting_id: int = Query(...,gt=0)):
    return place_spread_meeting_status(meeting_id)


# ---------------------------------------------------------------------
# Punting Form Routes (RRT Predictor v2)
# ---------------------------------------------------------------------

@app.get("/api/punting-form-meetings")
def api_punting_form_meetings(
    meeting_date: str,
):
    try:
        response = get_meetings_list(
            meeting_date=meeting_date
        )

        return simplify_meetings_response(response)

    except Exception as error:
        return {
            "success": False,
            "provider": "Punting Form",
            "error": str(error),
        }



@app.get("/api/punting-form-conditions")
def api_punting_form_conditions():
    try:
        response = get_conditions()
        return simplify_conditions_response(response)

    except Exception as error:
        return {
            "success": False,
            "provider": "Punting Form",
            "error": str(error),
        }


@app.get("/api/punting-form-ratings")
def api_punting_form_ratings(
    meeting_id: int,
):
    try:
        response = get_meeting_ratings(meeting_id=meeting_id)
        return simplify_ratings_response(response)

    except Exception as error:
        return {
            "success": False,
            "provider": "Punting Form",
            "meeting_id": meeting_id,
            "error": str(error),
        }


_PUBLIC_INTERNAL_PREDICTION_KEYS = {
    "score_breakdown", "weighted_breakdown", "factor_capture", "speed_profile",
    "historical_horse_profile", "historical_trainer_profile", "historical_jockey_profile",
    "pf_ai_strategy", "raw_component_scores", "weighted_component_scores", "scoring_weights",
}


def _compact_public_prediction_value(value: Any) -> Any:
    if isinstance(value, list):
        return [_compact_public_prediction_value(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _compact_public_prediction_value(item)
            for key, item in value.items()
            if key not in _PUBLIC_INTERNAL_PREDICTION_KEYS
        }
    return value


def _build_public_prediction_response(prediction_response: Dict[str, Any]) -> Dict[str, Any]:
    """Return the compact mobile/API response while retaining full capture internally."""
    factor_capture = prediction_response.get("factor_capture") or {}
    scratchings_merge = prediction_response.get("scratchings_merge") or {}
    ratings_merge = prediction_response.get("ratings_merge") or {}
    meeting_metadata_merge = prediction_response.get("meeting_metadata_merge") or {}

    return {
        "success": prediction_response.get("success", False),
        "provider": prediction_response.get("provider"),
        "source": prediction_response.get("source"),
        "prediction_type": prediction_response.get("prediction_type"),
        "model_version": prediction_response.get("model_version"),
        "meeting_id": prediction_response.get("meeting_id"),
        "meeting_date": prediction_response.get("meeting_date"),
        "country": prediction_response.get("country") or (meeting_metadata_merge.get("track") or {}).get("country"),
        "race_type": prediction_response.get("race_type") or "Horse",
        "track": prediction_response.get("track"),
        "timezone": prediction_response.get("timezone") or "Australia/Sydney",
        "track_condition": prediction_response.get("track_condition"),
        "weather": prediction_response.get("weather"),
        "eligible_race_count": prediction_response.get("eligible_race_count"),
        "excluded_barrier_trial_count": prediction_response.get("excluded_barrier_trial_count"),
        "runner_count": prediction_response.get("runner_count"),
        "prediction_summary": prediction_response.get("prediction_summary") or {},
        "predictions": prediction_response.get("predictions") or {},
        "factor_capture": {
            "version": factor_capture.get("version"),
            "capture_scope": factor_capture.get("capture_scope"),
            "status": factor_capture.get("status"),
            "runner_count": factor_capture.get("runner_count", 0),
            "race_count": factor_capture.get("race_count", 0),
        },
        "ratings_merge": {
            "ratings_success": ratings_merge.get("ratings_success"),
            "ratings_source": ratings_merge.get("ratings_source"),
            "ratings_matched_count": ratings_merge.get("ratings_matched_count"),
            "ratings_unmatched_count": ratings_merge.get("ratings_unmatched_count"),
        },
        "scratchings_merge": {
            "scratchings_success": scratchings_merge.get("scratchings_success"),
            "scratchings_source": scratchings_merge.get("scratchings_source"),
            "scratchings_available_count": scratchings_merge.get("scratchings_available_count"),
            "scratchings_excluded_count": scratchings_merge.get("scratchings_excluded_count"),
            "scratchings_unmatched_count": scratchings_merge.get("scratchings_unmatched_count"),
        },
        "active_weight_set_version": prediction_response.get("active_weight_set_version"),
        "timings": prediction_response.get("timings") or {},
    }


@app.get("/api/punting-form-predict")
def api_punting_form_predict(
    background_tasks: BackgroundTasks,
    meeting_id: int,
    race_number: int = 0,
    runs: int = 10,
):
    request_started = time.perf_counter()
    try:
        prediction_response = predict_meeting_from_punting_form(
            meeting_id=meeting_id,
            race_number=race_number,
            runs=runs,
        )

        if prediction_response.get("success"):
            persistence_started = time.perf_counter()
            snapshot = _save_prediction_snapshot(
                meeting_id=meeting_id,
                prediction_response=prediction_response,
            )
            prediction_response.setdefault("timings", {})["snapshot_and_factor_persistence_seconds"] = round(
                time.perf_counter() - persistence_started, 4
            )
            # Independent, non-betting readiness capture. No allocations are
            # exposed to the existing mobile client or prediction history.
            if race_number == 0 and PLACE_SPREAD_CAPTURE_ENABLED:
                try:
                    place_capture = record_place_spread_review(prediction_response)
                    if not place_capture.get("success"):
                        print(f"RRT_PLACE_SPREAD_CAPTURE_FAILED {place_capture.get('error')}",flush=True)
                except Exception as error:
                    print(f"RRT_PLACE_SPREAD_CAPTURE_FAILED {type(error).__name__}",flush=True)

            postgres_history = snapshot.get("postgres_history") or {}
            factor_history = snapshot.get("factor_capture_history") or {}
            prediction_response["prediction_history"] = {
                "saved": bool(postgres_history.get("success")),
                "saved_at": snapshot.get("saved_at"),
                "storage": "in_memory + PostgreSQL",
                "postgres_saved": bool(postgres_history.get("success")),
                "postgres_message": postgres_history.get("message"),
                "postgres_error": postgres_history.get("error"),
                "factor_capture_saved": bool(factor_history.get("success")),
                "factor_capture_saved_count": factor_history.get("saved_count"),
                "factor_capture_message": factor_history.get("message"),
                "factor_capture_error": factor_history.get("error"),
                "model_version": snapshot.get("model_version"),
                "note": "v2.23.1 persistence status is reported from the actual PostgreSQL save response; runner-factor capture is reported separately.",
            }

        public_build_started = time.perf_counter()
        public_response = _build_public_prediction_response(prediction_response)
        public_response["prediction_history"] = prediction_response.get("prediction_history") or {}
        public_response.setdefault("timings", {})["public_response_build_seconds"] = round(
            time.perf_counter() - public_build_started, 4
        )
        public_response["timings"]["total_api_request_seconds"] = round(
            time.perf_counter() - request_started, 4
        )
        print(
            f"RRT_API_TIMING meeting_id={meeting_id} stages={public_response.get('timings')}",
            flush=True,
        )

        # v2.23.1 retained optimisation: refresh profile caches after the compact
        # prediction response is returned, rather than blocking the live request.
        if prediction_response.get("success"):
            background_tasks.add_task(
                refresh_meeting_profiles,
                meeting_id,
                runs,
                False,
                True,
            )

        return public_response

    except Exception as error:
        return {
            "success": False,
            "provider": "Punting Form",
            "meeting_id": meeting_id,
            "error": str(error),
        }


@app.get("/api/punting-form-results")
def api_punting_form_results(
    meeting_id: int,
):
    try:
        raw_results = _get_punting_form_results(meeting_id=meeting_id)
        simplified_results = _simplify_punting_form_results(raw_results)

        if simplified_results.get("success"):
            simplified_results["postgres_history"] = save_results_snapshot_to_postgres(
                simplified_results
            )

        return simplified_results

    except Exception as error:
        return {
            "success": False,
            "provider": "Punting Form",
            "source": "Punting Form API - Results",
            "meeting_id": meeting_id,
            "error": str(error),
        }


@app.get("/api/punting-form-prediction-history")
def api_punting_form_prediction_history(
    meeting_id: Optional[int] = Query(None),
):
    if meeting_id is not None:
        snapshot = PREDICTION_HISTORY.get(str(meeting_id))

        if not snapshot:
            return {
                "success": False,
                "provider": "RRT Predictor",
                "source": "In-memory Prediction History",
                "meeting_id": meeting_id,
                "message": "No prediction snapshot found for this meeting. Run /api/punting-form-predict first.",
            }

        return {
            "success": True,
            "provider": "RRT Predictor",
            "source": "In-memory Prediction History",
            "meeting_id": meeting_id,
            "snapshot": snapshot,
        }

    return {
        "success": True,
        "provider": "RRT Predictor",
        "source": "In-memory Prediction History",
        "snapshot_count": len(PREDICTION_HISTORY),
        "meetings": [
            {
                "meeting_id": snapshot.get("meeting_id"),
                "track": snapshot.get("track"),
                "meeting_date": snapshot.get("meeting_date"),
                "saved_at": snapshot.get("saved_at"),
                "model_version": snapshot.get("model_version"),
            }
            for snapshot in PREDICTION_HISTORY.values()
        ],
    }


@app.get("/api/punting-form-performance")
def api_punting_form_performance(
    meeting_id: int,
):
    try:
        return _process_single_meeting_results(meeting_id=meeting_id)

    except Exception as error:
        return {
            "success": False,
            "provider": "RRT Predictor",
            "source": "RRT Predictor v2.23.1 Single-Factor Historical Simulation Suite",
            "meeting_id": meeting_id,
            "error": str(error),
        }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
    )