"""RRT Predictor v2.23.0: READ-ONLY historical factor readiness audit.

Run inside the existing backend environment: python rrt_v2_23_0_data_readiness_audit.py
Requires the existing database.py fetch_all/fetch_one functions and DB connection.
No schema updates, predictions, weight promotions or writes.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from typing import Any
from database import fetch_all, fetch_one

VERSION = "2.23.0-audit.1"


def present(value: Any) -> bool:
    return value is not None and str(value).strip().lower() not in ("", "null", "none", "unknown", "n/a")


def as_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def run() -> dict:
    # Aggregate in PostgreSQL; transfer only a bounded diagnostic sample.
    totals = fetch_one("""
        SELECT COUNT(*) AS runner_rows,
               COUNT(*) FILTER (WHERE actual_position = 1) AS winner_rows,
               COUNT(DISTINCT (meeting_id, race_number)) AS races,
               COUNT(DISTINCT meeting_id) AS meetings,
               MIN(meeting_date) AS earliest_date,
               MAX(meeting_date) AS latest_date,
               COUNT(*) FILTER (WHERE factor_json ? 'last10') AS last10_key_rows,
               COUNT(*) FILTER (WHERE NULLIF(BTRIM(factor_json->>'last10'), '') IS NOT NULL) AS last10_nonempty_rows,
               COUNT(*) FILTER (WHERE factor_json ? 'pf_ai') AS pf_ai_key_rows,
               COUNT(*) FILTER (WHERE NULLIF(BTRIM(factor_json#>>'{pf_ai,class_change}'), '') IS NOT NULL) AS class_change_nonempty_rows,
               COUNT(*) FILTER (WHERE factor_json ? 'historical_horse_profile') AS horse_profile_key_rows,
               COUNT(*) FILTER (WHERE factor_json ? 'speed_profile') AS speed_profile_key_rows
        FROM rrt_runner_factor_snapshots
        WHERE actual_position IS NOT NULL;
    """) or {}

    versions = fetch_all("""
        SELECT model_version, COUNT(*) AS runner_rows,
               COUNT(DISTINCT (meeting_id, race_number)) AS races,
               MIN(meeting_date) AS earliest_date, MAX(meeting_date) AS latest_date
        FROM rrt_runner_factor_snapshots
        WHERE actual_position IS NOT NULL
        GROUP BY model_version ORDER BY model_version;
    """) or []

    # Explicitly sample across recent dates; do not treat this as an unbiased
    # population-wide estimate of factor prevalence.
    sample = fetch_all("""
        SELECT meeting_date, model_version, factor_json
        FROM rrt_runner_factor_snapshots
        WHERE actual_position IS NOT NULL
        ORDER BY meeting_date DESC NULLS LAST, id DESC LIMIT 2000;
    """) or []
    pf_keys, horse_keys, speed_keys = Counter(), Counter(), Counter()
    class_values, spell_fields, form_fields = Counter(), Counter(), Counter()
    for row in sample:
        factor = as_dict(row.get("factor_json"))
        pf = as_dict(factor.get("pf_ai"))
        horse = as_dict(factor.get("historical_horse_profile"))
        speed = as_dict(factor.get("speed_profile"))
        pf_keys.update(pf.keys())
        horse_keys.update(horse.keys())
        speed_keys.update(speed.keys())
        if present(pf.get("class_change")):
            class_values[str(pf["class_change"])[:60]] += 1
        for key in list(factor) + list(horse) + list(pf):
            lower = str(key).lower()
            if any(term in lower for term in ("spell", "first_up", "second_up", "days_since", "last_start", "fresh")):
                spell_fields[str(key)] += 1
            if any(term in lower for term in ("form", "last10", "run_date", "start_date")):
                form_fields[str(key)] += 1

    def clean(rows):
        return json.loads(json.dumps(rows, default=str))

    return clean({
        "audit_version": VERSION,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "read_only": True,
        "production_weights_changed": False,
        "predictions_changed": False,
        "completed_snapshot_totals": totals,
        "model_version_coverage": versions,
        "recent_sample_size": len(sample),
        "recent_sample_note": "Most recent 2,000 rows; key inspection only, not population prevalence.",
        "recent_sample_fields": {
            "pf_ai_keys": dict(pf_keys.most_common(50)),
            "historical_horse_profile_keys": dict(horse_keys.most_common(50)),
            "speed_profile_keys": dict(speed_keys.most_common(50)),
            "class_change_values": dict(class_values.most_common(25)),
            "spell_related_keys": dict(spell_fields.most_common(50)),
            "form_related_keys": dict(form_fields.most_common(50)),
        },
        "interpretation_rules": {
            "class": "Only test if pre-race class_change is sufficiently populated and direction is unambiguous.",
            "form_trend": "Can be tested from pre-race last10; confirm oldest-to-newest ordering and spell separators first.",
            "first_second_up": "Require verified historical start dates and spell definitions; do not infer from result.",
            "rank5": "Compare promotion and demotion across ALL races, not winners alone, with chronological holdout.",
        },
    })


if __name__ == "__main__":
    print(json.dumps(run(), indent=2, default=str))
