"""Additive PostgreSQL persistence for Place-only research, no betting API.

The current Punting Form contract has no verified Place quotes or dividends.
Only the user-approved synthetic Place price and top-K finish scenario is
paper-simulated. Actual Place settlement remains unavailable.
"""
from collections import Counter
from datetime import date
import hashlib
import json
import os
from database import get_db_connection
from place_spread_engine import (
    BACKEND_VERSION, BASE_STAKE_CENTS, MARKET_TYPE, SOURCE_STATUS,
    CALIBRATION_STATUS, STRATEGIES, build_review, positive_int, now_utc,
    PAPER_SCENARIO_VERSION, PAPER_PROBABILITY_VERSION, PAPER_SCALE, PAPER_WEIGHT_SET,
    FAVOURITE_RATIO_12, LONGEST_RATIO_12, FAVOURITE_RATIO_18, LONGEST_RATIO_18,
    CURVE_EXPONENT, MIN_PAPER_ODDS, settle_paper_selection,
    utc_instant,
)

REVIEW_TABLE="rrt_place_spread_reviews"
RESULT_TABLE="rrt_place_spread_result_observations"
ENABLED=os.getenv("RRT_PLACE_SPREAD_CAPTURE_ENABLED","true").strip().lower()=="true"


def _safe_error(error):
    return type(error).__name__


def _json(x):
    return json.dumps(x,sort_keys=True,ensure_ascii=False,default=str,allow_nan=False,separators=(",",":"))


def init_place_spread_schema():
    """Create only new tables/indexes in one transaction. Never alter weights."""
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute("SET LOCAL statement_timeout = '30s'")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS rrt_place_spread_reviews (
                    id BIGSERIAL PRIMARY KEY,
                    meeting_id BIGINT NOT NULL CHECK (meeting_id>0),
                    meeting_date DATE,
                    track TEXT NOT NULL,
                    engine_version TEXT NOT NULL,
                    model_version TEXT NOT NULL,
                    weight_set TEXT NOT NULL,
                    market_type TEXT NOT NULL CHECK (market_type='place'),
                    reviewed_at TIMESTAMPTZ NOT NULL,
                    first_scheduled_start_utc TIMESTAMPTZ,
                    field_and_timing_valid BOOLEAN NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('no_qualifying_race','paper_simulated_selection')),
                    reason TEXT NOT NULL,
                    snapshot_json JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CONSTRAINT ux_rrt_place_spread_review_once UNIQUE(meeting_id, engine_version)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS rrt_place_spread_result_observations (
                    id BIGSERIAL PRIMARY KEY,
                    review_id BIGINT NOT NULL REFERENCES rrt_place_spread_reviews(id),
                    observed_at TIMESTAMPTZ NOT NULL,
                    result_digest TEXT NOT NULL,
                    status TEXT NOT NULL,
                    observation_json JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CONSTRAINT ux_rrt_place_spread_observation_once UNIQUE(review_id,result_digest)
                )
            """)
            cur.execute("""CREATE INDEX IF NOT EXISTS ix_rrt_place_spread_review_date
                           ON rrt_place_spread_reviews(meeting_date,reviewed_at)""")
            cur.execute("""CREATE INDEX IF NOT EXISTS ix_rrt_place_spread_observation_review
                           ON rrt_place_spread_result_observations(review_id,observed_at)""")
        return {"success":True,"engine_version":BACKEND_VERSION,"market_type":MARKET_TYPE,
                "tables":[REVIEW_TABLE,RESULT_TABLE],
                "indexes":["ux_rrt_place_spread_review_once","ux_rrt_place_spread_observation_once",
                           "ix_rrt_place_spread_review_date","ix_rrt_place_spread_observation_review"]}
    except Exception as error:
        return {"success":False,"error":_safe_error(error),"status":"place_schema_unavailable"}


def record_place_spread_review(prediction_response):
    """First complete-review attempt per meeting/engine version, no overwrites.

    A missing indicative Win input is an explicit discarded meeting. Re-reading
    the meeting later cannot convert the original failed review into a successful paper selection.
    Only fresh prediction responses with source evidence enter this table.
    """
    if not ENABLED:
        return {"success":True,"status":"disabled"}
    try:
        if prediction_response.get("success") is not True:
            return {"success":True,"status":"prediction_not_successful"}
        evidence=prediction_response.get("_place_spread_review_evidence") or {}
        mid=positive_int(prediction_response.get("meeting_id"))
        if evidence.get("requested_race_number")!=0 or not mid:
            return {"success":True,"status":"not_full_meeting_review"}
        # Avoid recomputing the bounded search on subsequent reviews.
        with get_db_connection() as conn,conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '5s'")
            cur.execute("""SELECT id,status,reason FROM rrt_place_spread_reviews
                           WHERE meeting_id=%s AND engine_version=%s""",(mid,BACKEND_VERSION))
            old=cur.fetchone()
            if old:
                return {"success":True,"status":"first_review_retained","review_id":old["id"],
                        "market_type":"place","simulation_status":old["status"],"reason":old["reason"]}
        review=build_review(prediction_response)
        if review is None:
            return {"success":True,"status":"not_full_meeting_review"}
        review["decision_completed_at"]=now_utc().isoformat()
        meeting_date=None
        try:
            meeting_date=date.fromisoformat(str(review.get("meeting_date"))[:10])
        except ValueError:
            review["review_field_and_timing_valid"]=False
            review["review_validation_issues"]=sorted(set(review["review_validation_issues"]+["missing_meeting_date"]))
            review["selections"]=[]
            review["status"]="no_qualifying_race"
            review["reason"]="missing_meeting_date"
        with get_db_connection() as conn,conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("SET LOCAL statement_timeout = '8s'")
            # Prevent an old/result-known review from being described as a
            # valid prospective review even when the provider schedule looks OK.
            cur.execute("""SELECT EXISTS(SELECT 1 FROM rrt_results_snapshots WHERE meeting_id=%s) AS result_exists,
                                  clock_timestamp() AS database_time""",(review["meeting_id"],))
            existing=cur.fetchone() or {}
            start=utc_instant(review.get("first_scheduled_start_utc"))
            db_now=utc_instant(existing.get("database_time"))
            completed=utc_instant(review["decision_completed_at"])
            if not start or not db_now or not completed or max(db_now,completed)>=start:
                review["review_field_and_timing_valid"]=False
                review["review_validation_issues"]=sorted(set(review["review_validation_issues"]+["decision_not_persisted_before_scheduled_start"]))
                review["selections"]=[]
                review["status"]="no_qualifying_race"
                if review["reason"] not in ("missing_indicative_win_pricing","indicative_win_price_capture_mismatch"):
                    review["reason"]="decision_timing_unverified"
            review["stored_result_already_present"]=bool(existing.get("result_exists"))
            if review["stored_result_already_present"]:
                review["review_field_and_timing_valid"]=False
                review["review_validation_issues"]=sorted(set(review["review_validation_issues"]+["prior_stored_results_present"]))
                review["selections"]=[]
                review["status"]="no_qualifying_race"
                if review["reason"] not in ("missing_indicative_win_pricing","indicative_win_price_capture_mismatch"):
                    review["reason"]="prior_stored_results_present"
            cur.execute("""
                INSERT INTO rrt_place_spread_reviews
                    (meeting_id,meeting_date,track,engine_version,model_version,weight_set,
                     market_type,reviewed_at,first_scheduled_start_utc,field_and_timing_valid,status,reason,snapshot_json)
                VALUES(%s,%s,%s,%s,%s,%s,'place',%s,%s,%s,%s,%s,%s::jsonb)
                ON CONFLICT (meeting_id,engine_version) DO NOTHING
                RETURNING id
                """,(review["meeting_id"],meeting_date,review["track"],BACKEND_VERSION,
                     review["model_version"],review["weight_set"],review["reviewed_at"],
                     review["first_scheduled_start_utc"],review["review_field_and_timing_valid"],
                     review["status"],review["reason"],_json(review)))
            row=cur.fetchone()
        return {"success":True,"status":"recorded" if row else "first_review_retained",
                "review_id":row["id"] if row else None,"market_type":"place",
                "simulation_status":review["status"] if row else "first_review_retained",
                "reason":review["reason"] if row else "duplicate_review_not_overwritten"}
    except Exception as error:
        return {"success":False,"status":"place_review_capture_failed","error":_safe_error(error)}


def _finish_observation(review,result):
    """Record finish observations separate from paid Place settlement.

    Never use the existing 'placegetters' top-three list, generic result 'price',
    priceSP, or Win dividends for Place settlement. Late scratches and field
    identity differences are classified, not substituted.
    """
    races=[]
    for r in result.get("races") or []:
        races.append({"race_id":positive_int(r.get("race_id")),
            "race_number":positive_int(r.get("race_number")),
            "runners":[{"runner_id":positive_int(x.get("runner_id")),
                        "tab_number":positive_int(x.get("tab_number")),
                        "horse_name":str(x.get("runner") or ""),
                        "finish_position":x.get("position")}
                        for x in (r.get("runners") or [])]})
    key=lambda r:(r.get("race_id"),r.get("race_number"))
    def field(r):
        entries=[(x.get("runner_id"),x.get("tab_number")) for x in r.get("runners") or []]
        if any(None in x for x in entries) or len(set(i for i,_ in entries))!=len(entries) or len(set(t for _,t in entries))!=len(entries):
            return None
        return set(entries)
    previous={key(r):r for r in review.get("races") or []}
    current={key(r):r for r in races}
    diffs=[]
    for k,r in previous.items():
        if k not in current:
            diffs.append({"race_id":k[0],"race_number":k[1],"reason":"result_race_not_present"})
        elif field(r) is None or field(current[k]) is None or field(r)!=field(current[k]):
            diffs.append({"race_id":k[0],"race_number":k[1],"reason":"result_field_identity_mismatch"})
    if len(current)!=len(races):
        diffs.append({"reason":"duplicate_result_race"})
    for k in set(current)-set(previous):
        diffs.append({"race_id":k[0],"race_number":k[1],"reason":"result_race_not_in_review"})
    valid_date=str(result.get("meeting_date") or "")[:10]==str(review.get("meeting_date") or "")[:10] and bool(review.get("meeting_date"))
    settled={}
    for item in review.get("selections") or []:
        if not valid_date:
            settled[item["strategy"]]={"status":"unresolved","reason":"selected_result_meeting_date_mismatch"}
        else:
            settled[item["strategy"]]=settle_paper_selection(item,review,races)
    return {"market_type":"place","source":str(result.get("source") or "Punting Form"),
            "meeting_id":review["meeting_id"],"source_results_updated":result.get("results_updated"),
            "races":races,"field_differences":diffs,
            "paid_places":None,"paid_place_dividends":None,
            "settlement_status":"unresolved_no_verified_place_settlement",
            "paper_settlements":settled,"paper_only":True,
            "review_field_and_timing_valid":review.get("review_field_and_timing_valid",False)}


def record_place_result_observation(result_snapshot):
    """Called after an existing results save; independent append-only observation."""
    if not ENABLED:
        return {"success":True,"status":"disabled"}
    try:
        mid=positive_int(result_snapshot.get("meeting_id"))
        if not mid or result_snapshot.get("success") is not True:
            return {"success":True,"status":"no_successful_result"}
        with get_db_connection() as conn,conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("SET LOCAL statement_timeout = '8s'")
            cur.execute("""SELECT id,snapshot_json FROM rrt_place_spread_reviews
                           WHERE meeting_id=%s AND engine_version=%s""",(mid,BACKEND_VERSION))
            row=cur.fetchone()
            if not row:
                return {"success":True,"status":"no_place_review"}
            review=row["snapshot_json"]
            if isinstance(review,str):
                review=json.loads(review)
            observation=_finish_observation(review,result_snapshot)
            payload=_json(observation)
            digest=hashlib.sha256(payload.encode("utf-8")).hexdigest()
            cur.execute("""INSERT INTO rrt_place_spread_result_observations
                            (review_id,observed_at,result_digest,status,observation_json)
                           VALUES(%s,%s,%s,%s,%s::jsonb)
                           ON CONFLICT (review_id,result_digest) DO NOTHING RETURNING id""",
                        (row["id"],now_utc(),digest,observation["settlement_status"],payload))
            inserted=cur.fetchone()
        return {"success":True,"status":"recorded" if inserted else "identical_observation_retained"}
    except Exception as error:
        return {"success":False,"status":"place_result_capture_failed","error":_safe_error(error)}


def _paper_summary(records):
    by={name:{"selected_meetings":0,"settled":0,"unresolved":0,"profitable":0,
              "stake_selected_cents":0,"settled_stake_cents":0,"return_cents":0,
              "stressed_return_cents":0,"max_drawdown_cents":0,"running_cents":0,
              "peak_cents":0,"unresolved_reasons":Counter(),"distinct_settled_dates":set()}
        for name in STRATEGIES}
    for record in records:
        picks=record.get("selections") or []
        outcomes=record.get("paper_settlements") or {}
        if isinstance(picks,str): picks=json.loads(picks)
        if isinstance(outcomes,str): outcomes=json.loads(outcomes)
        for item in picks:
            name=item["strategy"]
            if name not in by: continue
            target=by[name]
            target["selected_meetings"]+=1
            target["stake_selected_cents"]+=BASE_STAKE_CENTS
            outcome=outcomes.get(name) or {}
            if outcome.get("status")!="settled_paper_simulation":
                target["unresolved"]+=1
                target["unresolved_reasons"][outcome.get("reason") or "selected_result_not_observed"]+=1
                continue
            target["settled"]+=1
            target["settled_stake_cents"]+=BASE_STAKE_CENTS
            ret=int(outcome["estimated_return_cents"])
            target["return_cents"]+=ret
            target["stressed_return_cents"]+=int(outcome["stressed_estimated_return_cents"])
            target["profitable"]+=int(ret>BASE_STAKE_CENTS)
            target["distinct_settled_dates"].add(str(record.get("meeting_date")))
            target["running_cents"]+=ret-BASE_STAKE_CENTS
            target["peak_cents"]=max(target["peak_cents"],target["running_cents"])
            target["max_drawdown_cents"]=max(target["max_drawdown_cents"],target["peak_cents"]-target["running_cents"])
    out={}
    for name,v in by.items():
        settled=v["settled_stake_cents"]
        selected=v["stake_selected_cents"]
        out[name]={"selected_meetings":v["selected_meetings"],"settled_paper_simulations":v["settled"],
                  "unresolved_paper_simulations":v["unresolved"],"profitable_settled_paper_simulations":v["profitable"],
                  "distinct_settled_dates":len(v["distinct_settled_dates"]),
                  "selected_stake_dollars":selected/100,"settled_stake_dollars":settled/100,
                  "estimated_settled_return_dollars":v["return_cents"]/100,
                  "estimated_settled_net_dollars":(v["return_cents"]-settled)/100,
                  "estimated_settled_roi_percent":round(100*(v["return_cents"]-settled)/settled,4) if settled else None,
                  "stressed_estimated_settled_roi_percent":round(100*(v["stressed_return_cents"]-settled)/settled,4) if settled else None,
                  "all_selected_zero_return_for_unresolved_roi_lower_bound_percent":round(100*(v["return_cents"]-selected)/selected,4) if selected else None,
                  "approx_settled_drawdown_dollars":v["max_drawdown_cents"]/100,
                  "unresolved_reasons":dict(v["unresolved_reasons"])}
    return out


def place_spread_report():
    """Read-only synthetic Place report. Verified real betting ROI is null."""
    base={"engine_version":BACKEND_VERSION,"market_type":"place","simulation_only":True,
       "capture_enabled":ENABLED,"verified_place_quote_status":SOURCE_STATUS,
       "place_probability_status":CALIBRATION_STATUS,
       "verified_paid_place_settlement_status":"blocked_no_verified_paid_place_settlement",
       "pricing_scenario":PAPER_SCENARIO_VERSION,"probability_scenario":PAPER_PROBABILITY_VERSION,
       "paper_win_score_scale":PAPER_SCALE,"paper_weight_set":PAPER_WEIGHT_SET,
       "pricing_curve_anchors":{"12":{"favourite":float(FAVOURITE_RATIO_12),"longest":float(LONGEST_RATIO_12)},
                                 "18":{"favourite":float(FAVOURITE_RATIO_18),"longest":float(LONGEST_RATIO_18)}},
       "curve_exponent":CURVE_EXPONENT,
       "outside_anchor_range_policy":"hold_nearest_12_or_18_endpoint_ratios_mark_as_unvalidated",
       "minimum_estimated_place_odds":float(MIN_PAPER_ODDS),
       "paper_paid_places_rule":"8+ runners: assumed top 3; smaller fields: no paper selection",
       "prediction_selection_rule":"exactly five highest native RRT prediction scores, all staked",
       "stake_increment_dollars":1,
       "base_race_stake_dollars":BASE_STAKE_CENTS/100,
       "strategies":list(STRATEGIES),"live_betting_enabled":False,
       "verified_place_selections_enabled":False,"paper_scenario_enabled":ENABLED,
       "verified_place_roi":None,
       "message":"Synthetic Place scenario only. All selections and returns are hypothetical: estimated price ratios and assumed paid places, not executable quotes or actual dividends. The probability model is not independently calibrated for Place."}
    try:
        with get_db_connection() as conn,conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = '15s'")
            cur.execute("""
                SELECT COUNT(*) AS reviews,
                       COUNT(*) FILTER (WHERE field_and_timing_valid) AS fields_timing_valid,
                       COUNT(*) FILTER (WHERE NOT field_and_timing_valid) AS fields_timing_unverified,
                       COUNT(*) FILTER (WHERE reason='missing_indicative_win_pricing') AS discarded_missing_win_input_pricing,
                       COUNT(*) FILTER (WHERE status='paper_simulated_selection') AS reviews_with_paper_selections,
                       COUNT(*) FILTER (WHERE status='no_qualifying_race') AS no_qualifying_race_reviews,
                       COUNT(DISTINCT meeting_date) AS distinct_dates
                  FROM rrt_place_spread_reviews WHERE engine_version=%s
            """,(BACKEND_VERSION,))
            counts=dict(cur.fetchone() or {})
            cur.execute("""SELECT COUNT(*) AS outcome_observations,
                          COUNT(DISTINCT o.review_id) AS reviews_with_finish_observations
                          FROM rrt_place_spread_result_observations o JOIN rrt_place_spread_reviews r
                          ON r.id=o.review_id WHERE r.engine_version=%s""",(BACKEND_VERSION,))
            outcomes=dict(cur.fetchone() or {})
            cur.execute("""SELECT issue,COUNT(*) AS count FROM rrt_place_spread_reviews r
                   CROSS JOIN LATERAL jsonb_array_elements_text(r.snapshot_json->'review_validation_issues') AS j(issue)
                   WHERE r.engine_version=%s GROUP BY issue ORDER BY count DESC,issue""",(BACKEND_VERSION,))
            issues=[dict(row) for row in cur.fetchall()]
            cur.execute("""SELECT reason,COUNT(*) AS count FROM rrt_place_spread_reviews
                           WHERE engine_version=%s GROUP BY reason ORDER BY count DESC,reason""",(BACKEND_VERSION,))
            reasons=[dict(row) for row in cur.fetchall()]
            cur.execute("""SELECT r.meeting_date,r.snapshot_json->'selections' AS selections,
                                o.observation_json->'paper_settlements' AS paper_settlements
                          FROM rrt_place_spread_reviews r
                          LEFT JOIN LATERAL (SELECT observation_json FROM rrt_place_spread_result_observations x
                            WHERE x.review_id=r.id ORDER BY observed_at DESC,id DESC LIMIT 1) o ON TRUE
                          WHERE r.engine_version=%s AND r.status='paper_simulated_selection'
                          ORDER BY r.meeting_date,r.reviewed_at,r.id""",(BACKEND_VERSION,))
            records=list(cur.fetchall())
            paper=_paper_summary(records)
            # Keep estimated results outside the observed curve anchors
            # identifiable rather than mixing them invisibly.
            paper_bands={}
            for band in ("within_anchor_range_12_18","outside_anchor_range_endpoint_hold"):
                subset=[]
                for rec in records:
                    picks=rec.get("selections") or []
                    if isinstance(picks,str): picks=json.loads(picks)
                    matching=[item for item in picks if item.get("pricing_anchor_band")==band]
                    if matching: subset.append({**rec,"selections":matching})
                paper_bands[band]=_paper_summary(subset)
        return {**base,"success":True,"database_ready":True,**counts,**outcomes,
                "review_validation_issues":issues,"review_reasons":reasons,
                "paper_strategy_results":paper,"paper_results_by_pricing_anchor_band":paper_bands}
    except Exception as error:
        return {**base,"success":False,"database_ready":False,"error":_safe_error(error)}


def place_spread_meeting_status(meeting_id):
    """Read-only paper diagnostic, dollar allocations only; no internal ratios
    or probabilities in this meeting endpoint. Existing prediction API is unchanged."""
    try:
        with get_db_connection() as conn,conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = '10s'")
            cur.execute("""SELECT id,meeting_id,meeting_date,track,reviewed_at,model_version,weight_set,
                         field_and_timing_valid,status,reason,snapshot_json
                         FROM rrt_place_spread_reviews WHERE meeting_id=%s AND engine_version=%s""",
                         (meeting_id,BACKEND_VERSION))
            row=cur.fetchone()
        response={"success":True,"engine_version":BACKEND_VERSION,"market_type":"place",
                "simulation_only":True,"pricing_scenario":PAPER_SCENARIO_VERSION,
                "synthetic_prices":True,"verified_place_quotes":False,
                "base_race_stake_dollars":BASE_STAKE_CENTS/100,
                "status":row["status"] if row else "not_reviewed","review":None,"paper_selections":[]}
        if row:
            row=dict(row)
            snapshot=row.pop("snapshot_json")
            if isinstance(snapshot,str): snapshot=json.loads(snapshot)
            row["review_validation_issues"]=snapshot.get("review_validation_issues") or []
            response["review"]=row
            races={(r["race_id"],r["race_number"]):r for r in snapshot.get("races") or []}
            for item in snapshot.get("selections") or []:
                race=races[(item["race_id"],item["race_number"])]
                index={str(x["runner_id"]):x for x in race["runners"]}
                response["paper_selections"].append({"strategy":item["strategy"],
                    "race_number":item["race_number"],"assumed_paid_places":item["assumed_paid_places"],
                    "pricing_anchor_band":item.get("pricing_anchor_band"),
                    "total_simulated_stake_dollars":BASE_STAKE_CENTS/100,
                    "runners":[{"runner_id":index[i]["runner_id"],"tab_number":index[i]["tab_number"],
                        "horse_name":index[i]["horse_name"],"estimated_place_odds":float(index[i]["estimated_place_odds"]),
                        "simulated_stake_dollars":c/100} for i,c in item["stakes_cents"].items()]})
        return response
    except Exception as error:
        return {"success":False,"market_type":"place","status":"unavailable","error":_safe_error(error)}


def place_spread_learning_rows():
    x=place_spread_report()
    rows=[
        ["Market / mode","Place only / synthetic paper simulation"],
        ["Base total race stake","$10.00"],
        ["Synthetic price assumption","Field-size power curve: 12 runners 40%–15%; 18 runners 52%–8%; $1.01 floor"],
        ["Out-of-range field sizes","Nearest anchor endpoints held; not empirically validated"],
        ["Assumed paid places","8+ runners: top 3; smaller fields: no selection"],
        ["Selection rule","Exactly five highest RRT prediction scores; $1 minimum each"],
        ["Place probability model","Provisional sequential score model; not Place-calibrated"],
        ["Verified Place prices / settlement","Unavailable / unavailable"],
        ["First review captures",x.get("reviews","Unavailable")],
        ["Whole-meeting captures discarded (missing input price)",x.get("discarded_missing_win_input_pricing","Unavailable")],
        ["Complete field + scheduled timing checks passed",x.get("fields_timing_valid","Unavailable")],
        ["Reviews with paper selections",x.get("reviews_with_paper_selections","Unavailable")],
        ["Reviews with finish observations",x.get("reviews_with_finish_observations","Unavailable")],
    ]
    for name,v in (x.get("paper_strategy_results") or {}).items():
        roi=v.get("estimated_settled_roi_percent")
        rows.append([name.replace("_"," ").title(),f'{v["settled_paper_simulations"]} settled / {v["unresolved_paper_simulations"]} unresolved; synthetic ROI {roi:.2f}%' if roi is not None else f'{v["settled_paper_simulations"]} settled / {v["unresolved_paper_simulations"]} unresolved; synthetic ROI unavailable'])
    rows.append(["Verified real betting ROI","Not available"])
    return rows
