from typing import Any, Dict, List

from factor_analysis import get_factor_effectiveness_report
from database import fetch_one

RECOMMENDATION_VERSION = "2.23.0"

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
    "class_change": 0.0,
    "form_trend": 0.0,
    "spell_prep": 0.0,
}


def _active_model_weights() -> Dict[str, float]:
    try:
        row = fetch_one("SELECT weights_json FROM rrt_model_weight_sets WHERE status='Active' ORDER BY activated_at DESC NULLS LAST, created_at DESC LIMIT 1;") or {}
        raw = row.get("weights_json") or {}
        if isinstance(raw, dict) and raw:
            return {key: float(raw.get(key, value)) for key, value in CURRENT_MODEL_WEIGHTS.items()}
    except Exception:
        pass
    return dict(CURRENT_MODEL_WEIGHTS)

def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def _suggest_weight_change(factor: Dict[str, Any], dataset_confidence: str) -> Dict[str, Any]:
    key = factor.get("factor"); label = factor.get("label"); current_weight = _active_model_weights().get(str(key), 0.0)
    combined = _to_float(factor.get("combined_predictive_score")); winner_gap = _to_float(factor.get("winner_gap")); place_gap = _to_float(factor.get("place_gap")); sample_confidence = factor.get("confidence")
    if key in {"class_change", "form_trend", "spell_prep"} and (_to_float(factor.get("runner_count")) < 8000 or _to_float(factor.get("winner_count")) < 1000):
        recommended_weight = current_weight; direction = "Hold"; priority = "Low"; reason = "New factor requires at least 8000 scored completed runners and 1000 winners before recommendation."
    elif dataset_confidence in ["Low", "Early"] or sample_confidence == "Low":
        recommended_weight = current_weight; direction = "Hold"; priority = "Low"; reason = "Dataset is not mature enough for a reliable weight change."
    elif combined >= 0.18 and winner_gap > 5 and place_gap > 3:
        recommended_weight = current_weight + 2.0; direction = "Increase"; priority = "High"; reason = f"{label} has a strong positive relationship to both winners and placegetters."
    elif combined >= 0.10 and (winner_gap > 3 or place_gap > 2):
        recommended_weight = current_weight + 1.0; direction = "Slight Increase"; priority = "Medium"; reason = f"{label} shows useful positive separation in the completed runner dataset."
    elif combined <= -0.08 and winner_gap < 0 and place_gap < 0:
        recommended_weight = max(0.0, current_weight - 2.0); direction = "Reduce"; priority = "Medium"; reason = f"{label} is not separating successful runners and may be over-weighted."
    elif abs(combined) < 0.05:
        recommended_weight = max(0.0, current_weight - 1.0); direction = "Monitor / Possible Reduction"; priority = "Low"; reason = f"{label} has a very weak observed relationship to outcomes."
    else:
        recommended_weight = current_weight; direction = "Hold"; priority = "Medium"; reason = f"{label} has an observable but not decisive outcome relationship."
    return {"factor": key, "label": label, "current_weight": current_weight, "recommended_weight": round(recommended_weight, 2), "change": round(recommended_weight - current_weight, 2), "direction": direction, "priority": priority, "confidence": sample_confidence, "signal_strength": factor.get("signal_strength"), "combined_predictive_score": combined, "winner_gap": winner_gap, "place_gap": place_gap, "reason": reason}


def get_weight_recommendations() -> Dict[str, Any]:
    try:
        effectiveness = get_factor_effectiveness_report()
        if not effectiveness.get("success"):
            return effectiveness
        dataset = effectiveness.get("dataset") or {}; dataset_confidence = dataset.get("confidence") or "Low"
        recommendations: List[Dict[str, Any]] = [_suggest_weight_change(factor, dataset_confidence) for factor in effectiveness.get("factors") or []]
        increase = [item for item in recommendations if item.get("change", 0) > 0]
        reduce = [item for item in recommendations if item.get("change", 0) < 0]
        hold = [item for item in recommendations if item.get("change", 0) == 0]
        net_change = round(sum(_to_float(item.get("change")) for item in recommendations), 2)
        return {"success": True, "provider": "RRT Predictor", "recommendation_version": RECOMMENDATION_VERSION, "report": "weight_recommendations", "analysis_only": True, "prediction_model_changed": False, "dataset": dataset, "current_model_weights": _active_model_weights(), "factor_count": len(CURRENT_MODEL_WEIGHTS), "recommendations": recommendations, "summary": {"dataset_confidence": dataset_confidence, "increase_candidates": len(increase), "reduction_candidates": len(reduce), "hold_candidates": len(hold), "net_recommended_weight_change": net_change, "top_increase_candidates": sorted(increase, key=lambda item: item.get("change") or 0, reverse=True)[:5], "top_reduction_candidates": sorted(reduce, key=lambda item: item.get("change") or 0)[:5]}, "safety_note": "Recommendations are measured against the active PostgreSQL production weights. v2.23.0 autonomous control may evaluate these recommendations through Simulator and Replay; production changes remain governed by the Promotion Controller and its shadow/live mode."}
    except Exception as error:
        return {"success": False, "provider": "RRT Predictor", "recommendation_version": RECOMMENDATION_VERSION, "report": "weight_recommendations", "error": str(error)}
