"""RRT Predictor 2.23.1: pre-race Class Change, Form Trend and preparation factors.

Read-only batch history lookup; only runs strictly earlier than the target date.
Missing evidence is neutral (50), not a favourable inference.
"""
from collections import defaultdict
from datetime import date, datetime
import re
from typing import Any, Dict, List
from database import fetch_all


def _as_date(value):
    if isinstance(value, datetime): return value.date()
    if isinstance(value, date): return value
    if isinstance(value, str):
        try: return date.fromisoformat(value[:10])
        except ValueError: return None
    return None

def _number(v, default=None):
    try: return float(v)
    except (TypeError, ValueError): return default


def _clamp(x): return round(max(0., min(100., x)), 2)


def _class_level(label):
    """Return comparable within-family ordinal only; no invented cross-family hierarchy."""
    label = str(label or '').upper().strip().rstrip(';')
    m = re.search(r'\b(?:BENCHMARK|BM)\s*(\d+)\b', label)
    if m: return ('benchmark', float(m.group(1)))
    m = re.search(r'\b(?:CLASS|CL)\s*(\d+)\b|\(C([1-6])\)', label)
    if m: return ('class', float(m.group(1) or m.group(2)))
    if re.search(r'\b(?:MAIDEN|MDN)\b', label): return ('maiden', 0.)
    return (None, None)


def _class_score(target, history):
    t_family, t_value = _class_level(target)
    if not t_family or not history: return 50.
    previous = [(_class_level(r.get('race_class') or r.get('raceClass'))) for r in history[:3]]
    comparable = [v for family, v in previous if family == t_family and v is not None]
    if not comparable: return 50.
    delta = (sum(comparable) / len(comparable)) - t_value
    scale = 1.5 if t_family == 'benchmark' else 10.
    return _clamp(50 + delta * scale)


def _field_size(run):
    raw = run.get('raw_json') or {}
    if isinstance(raw, str):
        try:
            import json
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return None
    if not isinstance(raw, dict): return None
    for k in ('fieldSize','field_size','numberOfRunners','runnerCount','starters'):
        n = _number(raw.get(k))
        if n and n >= 2: return n
    return None


def _form_score(history):
    performances = []
    for run in history:
        pos = _number(run.get('position'))
        size = _field_size(run)
        if pos is None or pos < 1 or not size or pos > size: continue
        performances.append(100 * (size - pos) / max(size - 1, 1))
        if len(performances) >= 5: break
    if len(performances) < 5: return 50.
    recent = sum(performances[:2]) / 2
    earlier = sum(performances[2:5]) / 3
    return _clamp(50 + (recent - earlier) * .5)


def _spell_score(history, target_date):
    if not history: return 50.
    latest = _as_date(history[0].get('run_date'))
    target_date = _as_date(target_date)
    if latest is None or target_date is None: return 50.
    gap = (target_date - latest).days
    if gap < 0: return 50.
    # Prior preparation outcomes can inform readiness; time absent alone cannot.
    if gap >= 90:
        earlier_first_ups = []
        for i in range(len(history) - 1):
            current = _as_date(history[i].get('run_date')); previous = _as_date(history[i+1].get('run_date'))
            if not isinstance(current, date) or not isinstance(previous, date): continue
            if (current - previous).days >= 90:
                p = _number(history[i].get('position')); fs = _field_size(history[i])
                if p and fs and 1 <= p <= fs: earlier_first_ups.append(100 * (fs - p) / (fs - 1))
        return _clamp(50 + (sum(earlier_first_ups)/len(earlier_first_ups) - 50) * .4) if earlier_first_ups else 50.
    # Second-up: previous race was first-up after a >=90-day gap.
    if len(history) >= 2:
        d0, d1 = _as_date(history[0].get('run_date')), _as_date(history[1].get('run_date'))
        if isinstance(d0, date) and isinstance(d1, date) and (d0 - d1).days >= 90:
            p = _number(history[0].get('position')); fs = _field_size(history[0])
            if p and fs and 1 <= p <= fs: return _clamp(50 + (100*(fs-p)/(fs-1)-50)*.25)
    return 50.


def load_historical_factor_profiles(races: List[Dict[str, Any]], meeting_date: Any) -> Dict[str, Dict[str, Any]]:
    """Batch load prior dated runs; no same-day or later race history is used."""
    cutoff = _as_date(meeting_date)
    if cutoff is None: return {}
    runner_ids, names = set(), set()
    for race in races:
        for runner in race.get('runners') or []:
            rid = _number(runner.get('runner_id'))
            if rid and rid > 0: runner_ids.add(int(rid))
            name = str(runner.get('horse_name') or runner.get('runner') or '').strip().upper()
            if name: names.add(name)
    if not runner_ids and not names: return {}
    try:
        rows = fetch_all('''
            WITH ranked AS (
              SELECT horse_id, UPPER(TRIM(horse_name)) AS horse_name_key,
                     run_date, position, raw_json,
                     COALESCE(raw_json->>'raceClass',raw_json->>'race_class') AS race_class,
                     ROW_NUMBER() OVER (PARTITION BY COALESCE(horse_id::text, UPPER(TRIM(horse_name))) ORDER BY run_date DESC,id DESC) AS rn
              FROM rrt_horse_history
              WHERE run_date < %s
                AND (horse_id = ANY(%s) OR UPPER(TRIM(horse_name)) = ANY(%s))
                AND COALESCE(raw_json->>'raceClass','') NOT ILIKE '%%barrier trial%%'
            )
            SELECT * FROM ranked WHERE rn <= 25
        ''', (cutoff, list(runner_ids), list(names)))
    except Exception:
        return {}
    grouped = defaultdict(list)
    for row in rows:
        if row.get('horse_id'):
            grouped[f"ID:{int(row['horse_id'])}"].append(row)
        if row.get('horse_name_key'):
            grouped[f"NAME:{row['horse_name_key']}"].append(row)
    for history in grouped.values():
        history.sort(key=lambda r: (str(r.get('run_date') or ''), int(r.get('rn') or 0) * -1), reverse=True)
    result = {}
    for race in races:
        # The pre-race race title is preferred when it explicitly identifies a class.
        # Historical audits found contradictory post-race speed-history classes;
        # never use post-race class labels to infer the target.
        title = race.get('official_race_name') or race.get('race_name') or race.get('race_title')
        title_family, title_level = _class_level(title)
        target_class = title if title_family else (race.get('race_class') or race.get('class') or race.get('raceClass'))
        for runner in race.get('runners') or []:
            rid = _number(runner.get('runner_id'))
            name = str(runner.get('horse_name') or '').strip().upper()
            key = f'ID:{int(rid)}' if rid and rid > 0 else f'NAME:{name}'
            history = grouped.get(key) or grouped.get(f'NAME:{name}') or []
            result[key] = {
                'class_change_score': _class_score(target_class, history),
                'form_trend_score': _form_score(history),
                'spell_prep_score': _spell_score(history, cutoff),
                'history_count': len(history),
                'target_class': target_class,
                'latest_run_date': str(history[0].get('run_date')) if history else None,
                'cutoff_date': str(cutoff),
                'source': 'rrt_horse_history_pre_race',
                'prior_history_available': bool(history),
                'neutral_score_note': 'A score of 50 can represent absent or neutral evidence; no favourable inference.',
            }
    return result
