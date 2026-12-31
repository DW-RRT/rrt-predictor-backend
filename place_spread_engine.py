"""v2.24.0 Place-only paper-simulation mathematics and review validation.

No live betting, no Win-price substitution, no implied number of paid places.
The deployed paper scenario uses explicitly authorised synthetic Place
estimates from captured Win-price ranks; no true Place market or actual payout
is manufactured. A separately verified Place adapter remains unavailable.
"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_FLOOR
from itertools import combinations, permutations
from math import comb, exp, isfinite
from typing import Any, Dict

BACKEND_VERSION = "2.24.0"
MARKET_TYPE = "place"
BASE_STAKE_CENTS = 1000
STAKE_STEP_CENTS = 100
SELECTION_COUNT = 5
HAIRCUT = Decimal("0.05")
MAX_SCENARIOS = 5000
STRATEGIES = ("top5_place",)
SOURCE_STATUS = "blocked_no_verified_place_market_source"
CALIBRATION_STATUS = "provisional_place_order_model_not_place_calibrated"
PAPER_SCENARIO_VERSION = "synthetic-place-fieldsize-power-top5-v1"
PAPER_PROBABILITY_VERSION = "D-softmax-sequential-1.016009563391869"
PAPER_FIELD_ELIGIBILITY_POLICY = "exclude_unconfirmed_emergency_races_v1"
PAPER_SCALE = 1.016009563391869
PAPER_WEIGHT_SET = "2.23.1-config-d"
PAPER_MODEL_VERSION = "2.23.1"
FAVOURITE_RATIO_12 = Decimal("0.40")
LONGEST_RATIO_12 = Decimal("0.15")
FAVOURITE_RATIO_18 = Decimal("0.52")
LONGEST_RATIO_18 = Decimal("0.08")
CURVE_EXPONENT = 1.2895066171949847
MIN_ANCHOR_FIELD = 12
MAX_ANCHOR_FIELD = 18
MIN_PAPER_ODDS = Decimal("1.01")


def decimal_value(v):
    if v is None or isinstance(v, bool):
        raise ValueError("Missing numeric value")
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Invalid numeric value") from None
    if not d.is_finite():
        raise ValueError("Nonfinite numeric value")
    return d


def positive_int(v):
    try:
        d=decimal_value(v)
        if d>0 and d==d.to_integral_value():
            return int(d)
    except ValueError:
        pass
    return None


def utc_instant(v, explicitly_utc_field=False):
    """Only accept a full date and time. Never infer date from a clock-only value."""
    if isinstance(v, datetime):
        dt=v
    elif isinstance(v,str) and len(v.strip())>=16 and "T" in v.strip().replace(" ","T",1):
        try:
            dt=datetime.fromisoformat(v.strip().replace("Z","+00:00"))
        except ValueError:
            if not explicitly_utc_field:
                return None
            for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p"):
                try:
                    dt=datetime.strptime(v.strip(),fmt)
                    break
                except ValueError:
                    continue
            else:
                return None
    else:
        return None
    if dt.tzinfo is None:
        if not explicitly_utc_field:
            return None
        dt=dt.replace(tzinfo=timezone.utc)
    if dt.utcoffset() is None:
        return None
    return dt.astimezone(timezone.utc)


def now_utc():
    return datetime.now(timezone.utc)


def make_review_evidence(form_data, meeting_metadata, form_received_at, metadata_received_at,
                         scratchings_received_at, requested_race_number):
    """Capture field/schedule facts from the same source objects used for scoring.

    All source races are retained, including labelled trials and scratches, for
    independent coverage checks. Captured indicative Win priceSP is explicitly
    identified as an input to the user-approved synthetic Place scenario only.
    """
    def race_identity(r):
        return {"race_id":positive_int(r.get("race_id")),
                "race_number":positive_int(r.get("race_number")),
                "race_name":str(r.get("race_name") or ""),
                "race_class":str(r.get("race_class") or ""),
                "start_time_utc_raw":r.get("start_time_utc")}
    form=[]
    for r in form_data.get("races") or []:
        item=race_identity(r)
        item["runners"]=[{"runner_id":positive_int(x.get("runner_id")),
                          "tab_number":positive_int(x.get("tab_number")),
                          "horse_name":str(x.get("horse_name") or ""),
                          "indicative_win_price":x.get("price_sp"),
                          "scratched":x.get("scratched") is True,
                          "emergency":x.get("emergencyIndicator") is True}
                         for x in (r.get("runners") or [])]
        form.append(item)
    schedule=[]
    for r in meeting_metadata.get("races") or []:
        item=race_identity(r)
        item["declared_runner_count"]=positive_int(r.get("runner_count"))
        schedule.append(item)
    scratch=form_data.get("scratchings_merge") or {}
    return {"requested_race_number":requested_race_number,
            "form_success":form_data.get("success") is True,
            "metadata_success":meeting_metadata.get("success") is True,
            "metadata_meeting_id":positive_int(meeting_metadata.get("meeting_id")),
            "form_received_at":form_received_at.isoformat(),
            "metadata_received_at":metadata_received_at.isoformat(),
            "scratchings_received_at":scratchings_received_at.isoformat(),
            "scratchings_success":scratch.get("scratchings_success") is True,
            "scratchings_unmatched_count":scratch.get("scratchings_unmatched_count"),
            "schedule":schedule,"form":form}


def _trial(r):
    return "barrier trial" in (r.get("race_name","")+" "+r.get("race_class","")).lower()


def _unique_map(items,key):
    out={}
    for item in items:
        k=key(item)
        if k is None or k in out:
            raise ValueError("Duplicate or missing identity")
        out[k]=item
    return out


def build_review(prediction: Dict[str,Any], reviewed_at=None):
    """Build immutable Place-readiness capture. A failure never changes scoring."""
    reviewed_at=reviewed_at or now_utc()
    if reviewed_at.tzinfo is None:
        raise ValueError("Review timestamp must be timezone-aware")
    evidence=prediction.get("_place_spread_review_evidence") or {}
    meeting_id=positive_int(prediction.get("meeting_id"))
    if meeting_id is None or evidence.get("requested_race_number")!=0:
        return None # partial or non-native calls never consume the first-review slot
    capture=prediction.get("factor_capture") or {}
    model=str(prediction.get("model_version") or "")
    weight=str(prediction.get("active_weight_set_version") or "")
    problems=[]
    if not evidence.get("form_success"):
        problems.append("form_source_unverified")
    if not evidence.get("metadata_success") or evidence.get("metadata_meeting_id")!=meeting_id:
        problems.append("provider_schedule_unverified")
    if not evidence.get("scratchings_success") or evidence.get("scratchings_unmatched_count")!=0:
        problems.append("scratchings_source_or_matching_unverified")
    if capture.get("capture_scope")!="native_full_field" or not model or not weight:
        problems.append("non_native_or_missing_model_identity")
    form=evidence.get("form") or []
    schedule=evidence.get("schedule") or []
    started=[]
    starts={}
    races=[]
    missing_win_prices=False
    price_mismatch=False
    for item in schedule:
        start=utc_instant(item.get("start_time_utc_raw"),explicitly_utc_field=True)
        if start is None:
            problems.append("unverified_utc_schedule_time")
        elif not _trial(item):
            started.append(start)
            starts[(item.get("race_id"),item.get("race_number"))]=start
    # Strictly compare provider schedule and form race IDs AND numbers.
    ident=lambda r:(r.get("race_id"),r.get("race_number")) if r.get("race_id") and r.get("race_number") else None
    try:
        f=_unique_map(form,ident); sc=_unique_map(schedule,ident)
        if not f or set(f)!=set(sc) or len({k[0] for k in f})!=len(f) or len({k[1] for k in f})!=len(f):
            problems.append("provider_and_form_race_set_mismatch")
        for k in set(f)&set(sc):
            if _trial(f[k])!=_trial(sc[k]):
                problems.append("race_type_mismatch")
            if sc[k].get("declared_runner_count")!=len(f[k].get("runners") or []):
                problems.append("provider_and_form_runner_count_unverified")
    except ValueError:
        f={}; sc={}
        problems.append("ambiguous_provider_or_form_race_identity")
    rmap={}
    for r in capture.get("runners") or []:
        k=(positive_int(r.get("race_id")),positive_int(r.get("race_number")))
        rmap.setdefault(k,[]).append(r)
    eligible={k for k,r in f.items() if not _trial(r)}
    if not eligible or set(rmap)!=eligible or capture.get("race_count")!=len(eligible) or prediction.get("eligible_race_count")!=len(eligible):
        problems.append("incomplete_captured_competitive_meeting")
    if capture.get("runner_count")!=sum(len(v) for v in rmap.values()) or prediction.get("runner_count")!=sum(len(v) for v in rmap.values()):
        problems.append("capture_runner_count_mismatch")
    for k,rs in sorted(rmap.items(),key=lambda x:(x[0][1] or 0,x[0][0] or 0)):
        fr=f.get(k,{})
        # An unscratched emergency may or may not be accepted into the
        # starting field. The available provider fields cannot establish
        # that decision prospectively. Keep the native ranking unchanged,
        # preserve the source evidence, and exclude only this race from
        # paper spread eligibility. A confirmed scratching is not ambiguous.
        unconfirmed_emergencies=[{"runner_id":x.get("runner_id"),
                                  "tab_number":x.get("tab_number"),
                                  "horse_name":x.get("horse_name")}
                                 for x in fr.get("runners") or []
                                 if x.get("emergency") is True and x.get("scratched") is not True]
        try:
            all_form=_unique_map(fr.get("runners") or [],lambda r:r.get("runner_id"))
            nontab=set()
            # Reject nameless/unidentified active runners instead of treating them as scratched.
            active={i:r for i,r in all_form.items() if not r["scratched"] and not r["emergency"]}
            for x in active.values():
                try:
                    if decimal_value(x.get("indicative_win_price"))<=1:
                        raise ValueError
                except ValueError:
                    missing_win_prices=True
            ranked=_unique_map(rs,lambda r:positive_int(r.get("runner_id")))
            if set(active)!=set(ranked) or not active:
                problems.append("active_field_not_fully_scored")
            for i,x in ranked.items():
                tab=positive_int(x.get("tab_number"))
                y=active.get(i,{})
                if not tab or tab in nontab or tab!=y.get("tab_number") or str(x.get("runner") or x.get("horse_name") or "")!=y.get("horse_name"):
                    problems.append("runner_identity_mismatch")
                nontab.add(tab)
                if x.get("active_weight_set_version")!=weight:
                    problems.append("mixed_scoring_weight_sets")
                try:
                    win_input=decimal_value(y.get("indicative_win_price"))
                    capture_price=decimal_value(x.get("price"))
                    if win_input<=1 or capture_price<=1:
                        raise ValueError
                    if win_input!=capture_price:
                        price_mismatch=True
                except ValueError:
                    missing_win_prices=True
                try:
                    if not 0<=decimal_value(x.get("score"))<=100:
                        raise ValueError
                except ValueError:
                    problems.append("invalid_score")
        except ValueError:
            problems.append("ambiguous_field_identity")
        races.append({"race_id":k[0],"race_number":k[1],
                      "scheduled_start_utc":starts[k].isoformat() if k in starts else None,
                      "paid_places":None,"place_market_id":None,
                      "unconfirmed_emergency_runners":unconfirmed_emergencies,
                      "paper_field_eligibility_status":("excluded_unconfirmed_emergency_field"
                          if unconfirmed_emergencies else "no_unconfirmed_emergencies"),
                      "runners":[{"runner_id":positive_int(x.get("runner_id")),
                                  "tab_number":positive_int(x.get("tab_number")),
                                  "horse_name":str(x.get("runner") or x.get("horse_name") or ""),
                                  "score":x.get("score"),
                                  "score_breakdown":x.get("score_breakdown"),
                                  "scoring_weights":x.get("scoring_weights"),
                                  "active_weight_set_version":x.get("active_weight_set_version"),
                                  "indicative_win_price":x.get("price"),
                                  "estimated_place_odds":None} for x in rs]})
    earliest=min(started,default=None)
    if not earliest or reviewed_at>=earliest:
        problems.append("not_verified_before_first_competitive_race")
    for tag in ("form_received_at","metadata_received_at","scratchings_received_at"):
        t=utc_instant(evidence.get(tag))
        if t is None or t>reviewed_at or earliest is None or t>=earliest:
            problems.append("source_receipt_time_unverified")
    if missing_win_prices:
        problems.append("missing_or_invalid_indicative_win_prices")
    if price_mismatch:
        problems.append("indicative_win_price_capture_mismatch")
    problems=sorted(set(problems))
    review={"engine_version":BACKEND_VERSION,"market_type":MARKET_TYPE,
        "simulation_only":True,"meeting_id":meeting_id,"meeting_date":prediction.get("meeting_date"),
        "track":str(prediction.get("track") or ""),
        "model_version":model,"weight_set":weight,"reviewed_at":reviewed_at.isoformat(),
        "first_scheduled_start_utc":earliest.isoformat() if earliest else None,
        "source_evidence":evidence,"review_field_and_timing_valid":not problems,
        "review_validation_issues":problems,"races":races,
        "paper_field_eligibility_policy":PAPER_FIELD_ELIGIBILITY_POLICY,
        "paper_emergency_excluded_race_numbers":[r["race_number"] for r in races
                                                  if r["unconfirmed_emergency_runners"]],
        "place_quote_source":None,"place_quote_status":SOURCE_STATUS,
        "place_probability_status":CALIBRATION_STATUS,"base_stake_cents":BASE_STAKE_CENTS,
        "pricing_scenario":PAPER_SCENARIO_VERSION,"probability_scenario":PAPER_PROBABILITY_VERSION,
        "status":"no_qualifying_race","reason":"missing_indicative_win_pricing" if missing_win_prices else
            "indicative_win_price_capture_mismatch" if price_mismatch else "review_field_or_timing_unverified" if problems else "paper_model_not_evaluated",
        "selections":[]}
    if not problems:
        apply_paper_place_scenario(review)
    return review


def _compositions(total,k):
    if k==1:
        if total>=1:
            yield (total,)
        return
    for x in range(1,total-k+2):
        for tail in _compositions(total-x,k-1):
            yield (x,)+tail


def estimate_paper_place_odds(win_prices):
    """Approved power curve fitted to the 12- and 18-runner observations.

    Actual field size determines the market-rank percentile. Endpoint ratios
    interpolate across 12–18 runners; outside this observed anchor range we
    hold the nearest endpoint ratios (NOT empirical validation). Ties at the
    same Win price share the same distinct-price-group rank. Gross decimal
    estimate is rounded down to cents, with an explicit $1.01 floor.
    """
    prices={i:decimal_value(v) for i,v in win_prices.items()}
    if not prices or any(v<=1 for v in prices.values()):
        raise ValueError("Missing or invalid indicative Win pricing")
    levels=sorted(set(prices.values()))
    if len(levels)<2:
        raise ValueError("No distinct price ranks")
    n=len(prices)
    endpoint_field=min(MAX_ANCHOR_FIELD,max(MIN_ANCHOR_FIELD,n))
    t=Decimal(endpoint_field-MIN_ANCHOR_FIELD)/Decimal(MAX_ANCHOR_FIELD-MIN_ANCHOR_FIELD)
    f=FAVOURITE_RATIO_12+(FAVOURITE_RATIO_18-FAVOURITE_RATIO_12)*t
    l=LONGEST_RATIO_12+(LONGEST_RATIO_18-LONGEST_RATIO_12)*t
    band="within_anchor_range_12_18" if MIN_ANCHOR_FIELD<=n<=MAX_ANCHOR_FIELD else "outside_anchor_range_endpoint_hold"
    result={}
    for i,price in prices.items():
        rank=levels.index(price)
        # Distinct price levels keep co-favourites and co-longest horses
        # at identical endpoints, and prevent arbitrary tie-breaking.
        if rank==0: ratio=f
        elif rank==len(levels)-1: ratio=l
        else:
            x=rank/(len(levels)-1)
            ratio=l+(f-l)*Decimal(str((1-x)**CURVE_EXPONENT))
        raw=price*ratio
        rounded=raw.quantize(Decimal("0.01"),rounding=ROUND_FLOOR)
        final=max(MIN_PAPER_ODDS,rounded)
        result[i]={"estimated_place_odds":str(final),"ratio":str(ratio),
                   "floor_applied":rounded<MIN_PAPER_ODDS,
                   "pricing_anchor_band":band}
    return result


def assumed_paid_places(field_size):
    # The initial paper spread is restricted to the user's top-three finish
    # assumption in fields >=8. These are not verified bookmaker terms.
    return 3 if field_size>=8 else None


def provisional_joint_order_model(scores,paid_places):
    """Plackett-Luce finish-order assumption using the previously fitted
    winner-only D scale. This is not a validated Place calibration.
    Sum ordered probabilities into disjoint unordered top-K subsets.
    """
    ids=sorted(scores)
    if not 1<=paid_places<len(ids) or comb(len(ids),paid_places)>MAX_SCENARIOS:
        raise ValueError("Unsupported paper outcome count")
    max_score=max(float(s) for s in scores.values())
    exp_weights={i:exp(PAPER_SCALE*(float(scores[i])-max_score)/10.0) for i in ids}
    denom=sum(exp_weights.values())
    outcomes={}
    for order in permutations(ids,paid_places):
        weight=1.0
        remaining=denom
        for i in order:
            weight*=exp_weights[i]/remaining
            remaining-=exp_weights[i]
        key=tuple(sorted(order))
        outcomes[key]=outcomes.get(key,0.0)+weight
    total=sum(outcomes.values())
    if not isfinite(total) or total<=0 or abs(total-1)>1e-7:
        raise ValueError("Joint outcome distribution failed normalisation")
    return {k:v/total for k,v in outcomes.items()}


class PaperJointEvaluator:
    """Efficient exact evaluation of each proposed integer allocation against
    a finite joint top-three outcome model. All whole-dollar allocations
    to exactly five specified selections are enumerated; the search optimum
    is exact only within that paper model and stake constraint.
    """
    def __init__(self,odds,outcomes):
        self.odds={i:decimal_value(v) for i,v in odds.items()}
        self.joint={():1.0}
        for paid,p in outcomes.items():
            for k in range(1,len(paid)+1):
                for subset in combinations(paid,k):
                    self.joint[subset]=self.joint.get(subset,0.)+p
        self.marginal={i:self.joint.get((i,),0.) for i in odds}
        self.stressed={i:int((Decimal(1)+(q-1)*(1-HAIRCUT))*10000) for i,q in self.odds.items()}
        self.expected={i:self.marginal[i]*self.stressed[i]/10000 for i in odds}
        self.cache={}

    def intersections(self,ids):
        if ids not in self.cache:
            m=len(ids)
            values=[self.joint.get(tuple(ids[j] for j in range(m) if mask&(1<<j)),0.) for mask in range(1<<m)]
            # Möbius inversion converts inclusion probabilities to exact
            # intersection probabilities with the selected runners.
            for j in range(m):
                for mask in range(1<<m):
                    if not mask&(1<<j):
                        values[mask]-=values[mask|(1<<j)]
            values=[max(0.,v) for v in values]
            total=sum(values)
            if abs(total-1)>1e-7:
                raise ValueError("Invalid joint intersection probabilities")
            self.cache[ids]=[v/total for v in values]
        return self.cache[ids]

    def evaluate(self,allocation):
        ids=tuple(i for i,_ in allocation)
        units=sum(u for _,u in allocation)
        payouts=[u*self.stressed[i] for i,u in allocation]
        ev=sum(u*self.expected[i] for i,u in allocation)
        probs=self.intersections(ids)
        gross=[0]*(1<<len(ids))
        for mask in range(1,len(gross)):
            low=mask&-mask
            j=low.bit_length()-1
            gross[mask]=gross[mask^low]+payouts[j]
        p_profit=sum(p for mask,p in enumerate(probs) if gross[mask]>units*10000)
        return p_profit,ev

    def _best(self,allocations):
        best=None
        for alloc in allocations:
            prob,ev=self.evaluate(alloc)
            if len(alloc)!=SELECTION_COUNT or sum(u for _,u in alloc)!=10 or ev<=10+1e-9 or prob<=0:
                continue
            key=(round(prob,12),round(ev,10),tuple((-i,u) for i,u in alloc))
            if best is None or key>best[0]:
                best=(key,alloc)
        return best[1] if best else None

    def restricted(self,selected_ids):
        if len(selected_ids)!=SELECTION_COUNT or len(set(selected_ids))!=SELECTION_COUNT or not set(selected_ids)<=set(self.odds):
            return None
        ids=sorted(selected_ids)
        return self._best(tuple(zip(ids,u)) for u in _compositions(BASE_STAKE_CENTS//STAKE_STEP_CENTS,SELECTION_COUNT))

    def recommendation(self,allocation,strategy):
        if allocation is None: return None
        p,ev=self.evaluate(allocation)
        return {"strategy":strategy,"market_type":"place","simulation_only":True,
                "synthetic_prices":True,"base_stake_cents":BASE_STAKE_CENTS,
                "stakes_cents":{str(i):u*100 for i,u in allocation},
                "estimated_stressed_return_cents":round(ev*100,2),
                "model_assumed_probability_profit":p,
                "search_method":"exact_126_whole_dollar_allocations_top5"}


def paper_race_options(race):
    if race.get("unconfirmed_emergency_runners"):
        race["paper_status"]="excluded_unconfirmed_emergency_field"
        return []
    runners=race["runners"]
    ids=[r.get("runner_id") for r in runners]
    places=assumed_paid_places(len(runners))
    race["assumed_paid_places"]=places
    if places is None:
        race["paper_status"]="no_qualifying_race_fewer_than_eight_runners"
        return []
    if None in ids or len(set(ids))!=len(ids):
        raise ValueError("Invalid runner identities")
    quotes=estimate_paper_place_odds({r["runner_id"]:r["indicative_win_price"] for r in runners})
    race["pricing_anchor_band"]=next(iter(quotes.values()))["pricing_anchor_band"]
    for r in runners:
        r.update(quotes[r["runner_id"]])
    # The native capture retains production score ordering. Stable sorting
    # only by final prediction score honours the original tie order. Market
    # rank enters synthetic pricing only, not the membership of the spread.
    top5=sorted(runners,key=lambda r:-decimal_value(r["score"]))[:SELECTION_COUNT]
    top5_ids=[r["runner_id"] for r in top5]
    race["top5_prediction_runner_ids"]=top5_ids
    outcome_probs=provisional_joint_order_model({r["runner_id"]:r["score"] for r in runners},places)
    evaluator=PaperJointEvaluator({i:quotes[i]["estimated_place_odds"] for i in ids},outcome_probs)
    selection=evaluator.recommendation(evaluator.restricted(top5_ids),"top5_place")
    if not selection:
        race["paper_status"]="no_qualifying_race"
        return []
    selection.update({"race_id":race["race_id"],"race_number":race["race_number"],
                      "assumed_paid_places":places,"pricing_anchor_band":race["pricing_anchor_band"],
                      "top5_prediction_runner_ids":top5_ids,
                      "pricing_scenario":PAPER_SCENARIO_VERSION,
                      "probability_scenario":PAPER_PROBABILITY_VERSION})
    race["paper_status"]="paper_candidate"
    return [selection]


def apply_paper_place_scenario(review):
    # The scale was fitted before native D data, for Win likelihood only.
    # Restrict to that exact score model/weight set; no automatic changes to
    # promotion, or implied calibration under an unrelated promoted model.
    if review["model_version"]!=PAPER_MODEL_VERSION or review["weight_set"]!=PAPER_WEIGHT_SET:
        review["reason"]="paper_probability_model_not_applicable_to_weight_set"
        return
    from rrt_weight_management import CONFIG_D, engine_weights
    expected=engine_weights(CONFIG_D)
    try:
        for race in review["races"]:
            for r in race["runners"]:
                captured=r.get("scoring_weights") or {}
                if set(captured)!=set(expected) or any(abs(decimal_value(captured[k])-decimal_value(expected[k]))>Decimal("0.0000001") for k in expected):
                    review["reason"]="paper_probability_model_weight_mismatch"
                    return
        candidates={}
        for race in review["races"]:
            try:
                options=paper_race_options(race)
            except ValueError:
                race["paper_status"]="unsupported_synthetic_market_or_outcome_model"
                # A supplied valid Win field may still have no distinct prices
                # (or joint outcome limit); don't silently rank a partial pool.
                review["reason"]="paper_scenario_cannot_review_all_competitive_races"
                return
            for item in options:
                key=(round(item["model_assumed_probability_profit"],12),
                     item["estimated_stressed_return_cents"],-item["race_number"])
                name=item["strategy"]
                if name not in candidates or key>candidates[name][0]:
                    candidates[name]=(key,item)
        review["selections"]=[candidates[name][1] for name in STRATEGIES if name in candidates]
        excluded=review.get("paper_emergency_excluded_race_numbers") or []
        for item in review["selections"]:
            item["paper_field_eligibility_policy"]=PAPER_FIELD_ELIGIBILITY_POLICY
        if review["selections"]:
            review["status"]="paper_simulated_selection"
            review["reason"]=("synthetic_place_only_emergency_races_excluded"
                              if excluded else "synthetic_place_only")
        elif excluded and len(excluded)==len(review["races"]):
            review["reason"]="no_qualifying_race_unconfirmed_emergency_fields"
        else:
            review["reason"]="no_positive_stressed_paper_candidate"
    except Exception:
        review["selections"]=[]
        review["reason"]="paper_simulation_failed_closed"


def settle_paper_selection(selection,review,result_races):
    """Settle a synthetic top-K scenario only; never call it a paid Place
    dividend or an actual bookmaker settlement. No substitute races, reprice,
    dead-heat, late-scratching or deduction assumptions.
    """
    if selection.get("market_type")!="place" or selection.get("synthetic_prices") is not True:
        return {"status":"unresolved","reason":"not_a_synthetic_place_selection"}
    key=(selection["race_id"],selection["race_number"])
    found=[r for r in result_races if (r.get("race_id"),r.get("race_number"))==key]
    source=[r for r in review["races"] if (r.get("race_id"),r.get("race_number"))==key]
    if len(found)!=1 or len(source)!=1:
        return {"status":"unresolved","reason":"selected_result_race_missing_or_ambiguous"}
    rr=found[0]; original=source[0]
    try:
        pre=_unique_map(original["runners"],lambda r:r.get("runner_id"))
        post=_unique_map(rr["runners"],lambda r:r.get("runner_id"))
        if set(pre)!=set(post) or any(pre[i]["tab_number"]!=post[i]["tab_number"] or pre[i]["horse_name"].casefold().strip()!=post[i]["horse_name"].casefold().strip() for i in pre):
            return {"status":"unresolved","reason":"selected_result_field_changed"}
        positions={i:positive_int(r.get("finish_position")) for i,r in post.items()}
        if None in positions.values() or sorted(positions.values())!=list(range(1,len(pre)+1)):
            return {"status":"unresolved","reason":"incomplete_dead_heat_or_nonstandard_finish"}
        paid_places=selection["assumed_paid_places"]
        if paid_places!=assumed_paid_places(len(pre)):
            return {"status":"unresolved","reason":"assumed_paid_place_terms_mismatch"}
        stakes={int(i):v for i,v in selection["stakes_cents"].items()}
        if (sum(stakes.values())!=BASE_STAKE_CENTS or len(stakes)!=SELECTION_COUNT or
            any(not isinstance(v,int) or isinstance(v,bool) or v<STAKE_STEP_CENTS or v%STAKE_STEP_CENTS for v in stakes.values()) or
            set(stakes)!=set(original.get("top5_prediction_runner_ids") or []) or not set(stakes)<=set(pre)):
            return {"status":"unresolved","reason":"frozen_stakes_invalid"}
        paid={i for i,p in positions.items() if p<=paid_places}
        gross=Decimal(0); stress=Decimal(0)
        for i,s in stakes.items():
            if i in paid:
                q=decimal_value(pre[i]["estimated_place_odds"])
                gross+=Decimal(s)*q
                stress+=Decimal(s)*(1+(q-1)*(1-HAIRCUT))
        cents=int(gross.quantize(Decimal("1"),rounding=ROUND_HALF_UP))
        stressed=int(stress.quantize(Decimal("1"),rounding=ROUND_HALF_UP))
        return {"status":"settled_paper_simulation","paper_only":True,"assumed_paid_places":paid_places,
                "stake_cents":BASE_STAKE_CENTS,"estimated_return_cents":cents,
                "estimated_net_cents":cents-BASE_STAKE_CENTS,
                "stressed_estimated_return_cents":stressed,
                "hypothetically_paid_selected_runners":sum(i in paid for i in stakes)}
    except Exception:
        return {"status":"unresolved","reason":"paper_settlement_validation_failed"}
