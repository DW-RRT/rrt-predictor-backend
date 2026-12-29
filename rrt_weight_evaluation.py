"""Shared complete-field evidence for Simulator, Replay and adaptive training.
No writes. A snapshot predating stored results is necessary but not proof of
point-in-time availability before actual start. Reject mismatched fields.
"""
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import re, itertools
from database import get_db_connection
from rrt_weight_management import (FACTOR_KEYS, FACTOR_SCORE_COLUMNS, BREAKDOWN_KEYS,
    ENGINE_KEYS, NATIVE_16_VERSIONS, validate_weights)

def num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        n = Decimal(str(v).strip())
        return n if n.is_finite() else None
    except (ValueError, TypeError, InvalidOperation):
        return None


def positive_int(v):
    n = num(v)
    return int(n) if n is not None and n > 0 and n == n.to_integral_value() else None


def mapping(v):
    return v if isinstance(v, dict) else {}


def seq(v):
    return v if isinstance(v, list) else []


def timestamp(v):
    """Accept only explicitly timezone-qualified timestamps."""
    try:
        dt = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def day(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except (ValueError, TypeError):
        return None


def name_key(v):
    return re.sub(r"[^A-Z0-9]", "", str(v or "").upper())


def tab_name(r):
    t = positive_int(r.get("tab_number") or r.get("number"))
    n = name_key(r.get("runner_name") or r.get("runner") or r.get("horse_name"))
    return (t, n) if t is not None and n else None


def match_fields(left, right):
    """Match entire fields using runner ID, or unambiguous tab/name fallback."""
    if len(left) != len(right) or not left:
        return None
    ids, names = defaultdict(list), defaultdict(list)
    for i, r in enumerate(right):
        rid, tn = positive_int(r.get("runner_id")), tab_name(r)
        if rid is not None:
            ids[rid].append(i)
        if tn is not None:
            names[tn].append(i)
    used, out = set(), []
    for r in left:
        rid, tn = positive_int(r.get("runner_id")), tab_name(r)
        choices = ids[rid] if rid in ids else names[tn] if tn is not None else []
        if len(choices) != 1 or choices[0] in used:
            return None
        i = choices[0]
        match = right[i]
        other_id, other_tn = positive_int(match.get("runner_id")), tab_name(match)
        if rid is not None and other_id is not None and rid != other_id:
            return None
        if tn is not None and other_tn is not None and tn != other_tn:
            return None
        used.add(i)
        out.append(match)
    return out


def key_match(left, right):
    """Require unique matching runner_key values and agreeing scores/prices."""
    if len(left) != len(right):
        return None
    index = {str(r.get("runner_key")): r for r in right if r.get("runner_key")}
    if len(index) != len(right):
        return None
    keys = [str(r.get("runner_key")) for r in left if r.get("runner_key")]
    if len(keys) != len(left) or len(set(keys)) != len(keys) or set(keys) != set(index):
        return None
    ordered = [index[k] for k in keys]
    for a, b in zip(left, ordered):
        if num(a.get("final_score")) != num(b.get("score")):
            return None
        if num(a.get("market_price")) != num(b.get("price")):
            return None
        rid1, rid2 = positive_int(a.get("runner_id")), positive_int(b.get("runner_id"))
        if rid1 is not None and rid2 is not None and rid1 != rid2:
            return None
        if tab_name(a) and tab_name(b) and tab_name(a) != tab_name(b):
            return None
        w1, w2 = a.get("weight_set"), b.get("active_weight_set_version")
        if w1 and w2 and str(w1) != str(w2):
            return None
    return ordered


def _stream(conn,sql,name,params):
    # The existing database connection uses RealDictCursor by default.
    with conn.cursor(name=name) as cur:
        cur.itersize=50 if name in ("predictions","results") else 500
        cur.execute(sql,params)
        for row in cur:
            yield dict(row)


def _race_payload(runners, meeting_date, created, saved=None, race_id=None):
    return {"runners":runners,"meeting_date":day(meeting_date),"created_at":timestamp(created),
            "saved_at":timestamp(saved),"race_id":positive_int(race_id)}


def _assessment(rows, res, pred):
    if not pred or not res or len(rows)<4:
        return False
    meeting_date=pred["meeting_date"]
    if meeting_date is None or res["meeting_date"]!=meeting_date or any(day(r["meeting_date"])!=meeting_date for r in rows):
        return False
    actual=match_fields(rows,res["runners"])
    if actual is None:
        return False
    positions=[positive_int(r.get("position")) for r in actual]
    if any(p is None for p in positions) or sorted(positions)!=list(range(1,len(rows)+1)):
        return False
    if any(positive_int(r.get("actual_position"))!=p for r,p in zip(rows,positions)):
        return False
    snapshots=key_match(rows,pred["runners"])
    if snapshots is None:
        return False
    ids={positive_int(x.get("race_id")) for x in rows+snapshots+res["runners"]}
    ids.discard(None)
    ids.update(v for v in (pred["race_id"],res["race_id"]) if v is not None)
    if len(ids)>1:
        return False
    saved,created,finished=pred["saved_at"],pred["created_at"],res["created_at"]
    if not saved or not created or not finished or max(saved,created)>=finished or max(saved,created).date()>meeting_date:
        return False
    weight_ids={str(x.get("active_weight_set_version") or "") for x in snapshots}
    if len(weight_ids)!=1 or "" in weight_ids or any(str(r.get("weight_set") or "") not in weight_ids for r in rows):
        return False
    approved=None
    for row,snap in zip(rows,snapshots):
        bd=mapping(snap.get("score_breakdown"))
        wb=mapping(snap.get("weighted_breakdown"))
        sw=mapping(snap.get("scoring_weights"))
        try:
            if set(sw)!=set(ENGINE_KEYS.values()):
                return False
            values={k:round(float(num(sw[ENGINE_KEYS[k]]))*100,2) for k in FACTOR_KEYS}
            weights=validate_weights(values)
            if any(abs(float(num(sw[ENGINE_KEYS[k]]))-weights[k]/100)>1e-7 for k in FACTOR_KEYS):
                return False
            if approved is None: approved=weights
            if approved!=weights: return False
            for k,col in FACTOR_SCORE_COLUMNS.items():
                v=num(row.get(col))
                if v is None or not 0<=v<=100 or v!=num(bd.get(BREAKDOWN_KEYS[k])):
                    return False
                weighted=num(wb.get(BREAKDOWN_KEYS[k]))
                if weighted is None or abs(float(weighted)-float(v)*weights[k]/100)>0.000051:
                    return False
            if abs(sum(float(row[col])*weights[k]/100 for k,col in FACTOR_SCORE_COLUMNS.items())-float(num(snap.get("score"))))>0.101:
                return False
        except (ValueError, TypeError, ArithmeticError):
            return False
    return True


def load_evaluation_rows(min_meeting_date=None,max_meeting_date=None,model_version=None):
    versions=list(NATIVE_16_VERSIONS)
    if model_version is not None:
        if model_version not in versions:
            return []
        versions=[model_version]
    where=["model_version=ANY(%s)","meeting_date IS NOT NULL"]; params=[versions]
    if min_meeting_date:
        where.append("meeting_date >= %s");params.append(min_meeting_date)
    if max_meeting_date:
        where.append("meeting_date <= %s");params.append(max_meeting_date)
    condition=" AND ".join(where)
    predictions={};results={};eligible={}
    with get_db_connection() as conn:
        conn.set_session(readonly=True,isolation_level="REPEATABLE READ",autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='300s';")
            cur.execute("SET LOCAL TIME ZONE 'UTC';")
        psql=f"""SELECT meeting_id, model_version, meeting_date, created_at, prediction_json
                   FROM rrt_prediction_snapshots WHERE {condition} ORDER BY meeting_id,model_version"""
        for row in _stream(conn,psql,"predictions",tuple(params)):
            data=mapping(row["prediction_json"]);cap=mapping(data.get("factor_capture"))
            if cap.get("capture_scope")!="native_full_field": continue
            per=defaultdict(list)
            for runner in seq(cap.get("runners")):
                if not isinstance(runner,dict): continue
                rn=positive_int(runner.get("race_number"))
                if rn is None: continue
                per[rn].append({k:runner.get(k) for k in ("runner_key","runner_id","tab_number","number","runner",
                    "horse_name","race_id","score","price","active_weight_set_version","score_breakdown","weighted_breakdown","scoring_weights")})
            for rn,runners in per.items():
                key=(row["meeting_id"],row["model_version"],rn)
                if key in predictions: predictions[key]=None;continue
                ids={positive_int(r.get("race_id")) for r in runners}-{None}
                if len(ids)>1: predictions[key]=None;continue
                predictions[key]=_race_payload(runners,row["meeting_date"],row["created_at"],data.get("saved_at"),next(iter(ids),None))
        q=f"""SELECT meeting_id,meeting_date,created_at,result_json FROM rrt_results_snapshots
              WHERE meeting_id IN (SELECT DISTINCT meeting_id FROM rrt_runner_factor_snapshots WHERE {condition}) ORDER BY meeting_id"""
        for row in _stream(conn,q,"results",tuple(params)):
            for race in seq(mapping(row["result_json"]).get("races")):
                if not isinstance(race,dict): continue
                rn=positive_int(race.get("race_number"))
                if rn is None: continue
                key=(row["meeting_id"],rn)
                if key in results: results[key]=None;continue
                runners=[{k:r.get(k) for k in ("runner_id","tab_number","runner","position")} for r in seq(race.get("runners")) if isinstance(r,dict)]
                results[key]=_race_payload(runners,row["meeting_date"],row["created_at"],race_id=race.get("race_id"))
        q=f"""SELECT meeting_id,model_version,track,meeting_date,race_id,race_number,
              runner_key,runner_id,runner_name,tab_number,final_score,confidence,market_price,market_rank,
              actual_position,actual_price,hit_win,hit_place,factor_json->>'active_weight_set_version' AS weight_set,
              {', '.join(FACTOR_SCORE_COLUMNS.values())}
              FROM rrt_runner_factor_snapshots WHERE {condition}
              ORDER BY meeting_id,model_version,race_number,runner_key"""
        for key,group in itertools.groupby(_stream(conn,q,"factors",tuple(params)),key=lambda r:(r["meeting_id"],r["model_version"],r["race_number"])):
            rows=list(group)
            if key[2] is None: continue
            physical=(key[0],key[2]);pred=predictions.get(key)
            if not _assessment(rows,results.get(physical),pred): continue
            # One physical race once. Prefer earliest captured benchmark;
            # an explicitly requested model version is still respected.
            priority=(max(pred["saved_at"],pred["created_at"]),key[1])
            if physical not in eligible or priority<eligible[physical][0]:
                eligible[physical]=(priority,rows)
    return [r for _,rows in sorted(eligible.values(),key=lambda item:item[0]) for r in rows]
