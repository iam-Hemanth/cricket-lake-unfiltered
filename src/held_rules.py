"""Narrow parser rules for the held-match fixes (H1).

Each rule is conditioned on the exact contradiction it repairs, so a match
that already reconciles with its scorecard is left untouched.
"""
from src import source_facts


NON_DISMISSAL_KINDS = frozenset({"retired hurt", "retired not out", "not out"})
DISMISSAL_KINDS = frozenset({
    "caught", "caught and bowled", "bowled", "lbw", "run out", "stumped",
    "hit wicket", "handled the ball", "obstructing the field",
    "hit the ball twice", "timed out", "retired out",
})
#: Dismissals where the card out batter must be the striker on the delivery.
STRIKER_DISMISSAL_KINDS = frozenset({
    "caught", "caught and bowled", "bowled", "lbw", "stumped",
    "hit wicket", "handled the ball", "hit the ball twice",
})


def _id(value):
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def card_marks_not_out(entry):
    """Whether the scorecard marks this batter not out.

    ESPN writes ``isOut: false`` with dismissal type 12 ("not out"); older
    rows may only carry the text.
    """
    if not isinstance(entry, dict):
        return False
    if entry.get("isOut") is False:
        return True
    if entry.get("dismissalType") == 12:
        return True
    return source_facts.dismissal_text(entry) == "not out"


def ignore_commentary_wicket(
    card_not_out,
    inn_num,
    out_internal_id,
    dismissal_type,
    delivery_batter_id=None,
    card_out_ids_at_marker=None,
):
    """Ignore a commentary wicket event for a batter the card marks not out.

    Code 11 is left to the explicit retired-not-out rule, and code 13 is the
    card's own retired-hurt non-dismissal event.

    When the ignored batter is the striker and the card records a different
    out batter at the same delivery, keep the event so the innings is not
    left with one fewer wicket if the card rebuild is refused.
    """
    if out_internal_id is None:
        return False
    if (inn_num, out_internal_id) not in card_not_out:
        return False
    if dismissal_type in (11, 13):
        return False
    if (delivery_batter_id is not None
            and out_internal_id == delivery_batter_id
            and card_out_ids_at_marker
            and any(out_id != out_internal_id
                    for out_id in card_out_ids_at_marker)):
        return False
    return True


def card_out_batters(inn, kind_map):
    """The scorecard's dismissed batters, ordered by fall of wicket."""
    out = []
    for index, entry in enumerate(inn.get("inningBatsmen") or []):
        if entry.get("isOut") is not True:
            continue
        kind = kind_map.get(entry.get("dismissalType"), "unknown")
        if kind in NON_DISMISSAL_KINDS:
            continue
        player = entry.get("player") or {}
        out.append({
            "internal_id": _id(player.get("id")),
            "name": player.get("name"),
            "kind": kind,
            "fow_overs": entry.get("fowOvers"),
            "ball_overs_actual": entry.get("ballOversActual"),
            "wicket_number": entry.get("fowWicketNum"),
            "index": index,
        })
    out.sort(key=lambda item: (
        item["wicket_number"] if type(item["wicket_number"]) is int else 10 ** 6,
        item["index"],
    ))
    return out


def drop_trailing_deliveries(raw_balls, inn, normalization_notes=None):
    """Drop deliveries after the scorecard's legal-ball count when the total matches.

    Only fires when the innings has more legal deliveries than the card, the
    cumulative source total on the Nth legal delivery already equals the
    scorecard runs, and every trailing delivery comes after that point (the
    shape of post-abandonment phantom deliveries). A seven-ball over in the
    middle of an innings is not a trailing delivery and is left alone.
    """
    legal_total = sum(1 for ball in raw_balls if _is_legal_raw(ball))
    expected = inn.get("balls")
    score_runs = inn.get("runs")
    if (type(expected) is not int or expected <= 0 or type(score_runs) is not int
            or legal_total <= expected or not raw_balls):
        return raw_balls
    # Only phantom legal deliveries: nothing after the scorecard legal-ball
    # count may be a wide or no-ball (it would mean an earlier short over,
    # not a delivery after the innings ended).
    legal_seen = 0
    for ball in raw_balls:
        if legal_seen >= expected and not _is_legal_raw(ball):
            return raw_balls
        if _is_legal_raw(ball):
            legal_seen += 1
    legal = 0
    for index, ball in enumerate(raw_balls):
        if not _is_legal_raw(ball):
            continue
        legal += 1
        if legal != expected:
            continue
        if ball.get("totalInningRuns") != score_runs:
            return raw_balls
        if index >= len(raw_balls) - 1:
            return raw_balls
        dropped = raw_balls[index + 1:]
        # A card dismissal in the tail means an earlier extra ball shifted
        # the count; this is not a post-innings delivery.
        if any(ball.get("isWicket") for ball in dropped):
            return raw_balls
        dropped_markers = {str(ball.get("oversActual")) for ball in dropped}
        for entry in inn.get("inningBatsmen") or []:
            if entry.get("isOut") is not True:
                continue
            for key in ("fowOvers", "ballOversActual"):
                value = entry.get(key)
                if value is not None and str(value) in dropped_markers:
                    return raw_balls
        if normalization_notes is not None:
            for ball_dropped in dropped:
                normalization_notes.append({
                    "source_ball_id": ball_dropped.get("id"),
                    "field": "delivery",
                    "source_value": str(ball_dropped.get("oversActual")),
                    "normalized_value": "dropped",
                    "rule_id": "trailing_post_innings_delivery",
                })
        return raw_balls[:index + 1]
    return raw_balls


def _is_legal_raw(ball):
    return not (ball.get("wides") or 0) and not (ball.get("noballs") or 0)


def _ball_components(ball):
    values = {}
    for key in ("batsmanRuns", "wides", "noballs", "byes", "legbyes", "penalties", "totalRuns"):
        value = ball.get(key)
        value = 0 if value is None else value
        if type(value) is not int or value < 0:
            return None
        values[key] = value
    if values["totalRuns"] != (values["batsmanRuns"] + values["wides"] + values["noballs"]
                               + values["byes"] + values["legbyes"] + values["penalties"]):
        return None
    return values


def normalize_single_phantom_no_ball(raw_balls, inn, normalization_notes=None):
    """Drop the sole commentary no-ball when the card and all bowlers say zero.

    The delivery is kept as a legal ball with its bat runs; the no-ball run is
    removed. Only fires when that change reconciles the card runs, card legal
    balls and the bowler's card balls/conceded.
    """
    extras = inn.get("extras") if isinstance(inn.get("extras"), dict) else {}
    card_noballs = inn.get("noballs")
    if card_noballs is None:
        card_noballs = extras.get("noballs")
    if card_noballs != 0:
        return raw_balls
    bowlers = inn.get("inningBowlers") or []
    if not bowlers or any((entry.get("noballs") or 0) != 0 for entry in bowlers):
        return raw_balls
    no_ball_balls = [ball for ball in raw_balls if (ball.get("noballs") or 0) > 0]
    if len(no_ball_balls) != 1:
        return raw_balls
    target = no_ball_balls[0]
    target_components = _ball_components(target)
    if target_components is None:
        return raw_balls
    noballs = target_components["noballs"]
    if (noballs <= 0 or target_components["wides"] or target_components["byes"]
            or target_components["legbyes"] or target_components["penalties"]):
        return raw_balls
    new_total = target_components["totalRuns"] - noballs
    if new_total < 0 or new_total != target_components["batsmanRuns"]:
        return raw_balls
    totals = []
    for ball in raw_balls:
        components = _ball_components(ball)
        if components is None:
            return raw_balls
        totals.append(components)
    legal_after = sum(1 for ball, c in zip(raw_balls, totals)
                      if _is_legal_raw(ball) or ball is target)
    runs_after = sum(c["totalRuns"] for c in totals) - noballs
    if inn.get("balls") is not None and legal_after != inn.get("balls"):
        return raw_balls
    if inn.get("runs") is not None and runs_after != inn.get("runs"):
        return raw_balls
    # The card innings extras must show no other no-balls either, when stated.
    card_extras = inn.get("extras") if isinstance(inn.get("extras"), dict) else {}
    if card_extras.get("noballs", 0) != 0:
        return raw_balls
    bowler_id = _id(target.get("bowlerPlayerId"))
    card_bowler = None
    for entry in bowlers:
        if _id((entry.get("player") or {}).get("id")) == bowler_id:
            card_bowler = entry
            break
    if card_bowler is None:
        return raw_balls
    bowler_balls_after = sum(
        1 for ball, c in zip(raw_balls, totals)
        if _id(ball.get("bowlerPlayerId")) == bowler_id and (_is_legal_raw(ball) or ball is target)
    )
    bowler_conceded_after = sum(
        c["batsmanRuns"] + c["wides"] + c["noballs"] for ball, c in zip(raw_balls, totals)
        if _id(ball.get("bowlerPlayerId")) == bowler_id
    ) - noballs
    if (card_bowler.get("balls") is not None and card_bowler.get("balls") != bowler_balls_after):
        return raw_balls
    if (card_bowler.get("conceded") is not None and card_bowler.get("conceded") != bowler_conceded_after):
        return raw_balls
    replacement = dict(target)
    replacement["noballs"] = 0
    replacement["totalRuns"] = new_total
    result = [replacement if ball is target else ball for ball in raw_balls]
    if normalization_notes is not None:
        normalization_notes.append({
            "source_ball_id": target.get("id"),
            "field": "extras.noballs",
            "source_value": noballs,
            "normalized_value": 0,
            "rule_id": "single_phantom_no_ball",
        })
    return result


def final_delivery_overshoot(deliveries, inn, normalization_notes=None):
    """Correct a final-ball boundary that overshoots the scorecard by a confirmed amount.

    Only fires when the card total and the striker's card runs are both lower
    than the commentary by the same difference, the last delivery is a legal
    four with no extras, and the corrected ball is scorecard runs minus the
    cumulative total before it.
    """
    if not deliveries:
        return False
    final = deliveries[-1]
    score_runs = inn.get("runs")
    commentary_final = final.get("total_inning_runs")
    if type(score_runs) is not int or type(commentary_final) is not int:
        return False
    if score_runs >= commentary_final:
        return False
    if not final.get("is_legal") or final.get("boundary") != "four":
        return False
    if final.get("extras") or final.get("runs", {}).get("extras") != 0:
        return False
    runs = final.get("runs") or {}
    if runs.get("batter") != runs.get("total"):
        return False
    if (inn.get("balls") is not None
            and sum(1 for delivery in deliveries if delivery.get("is_legal")) != inn.get("balls")):
        return False
    striker_id = final.get("batter_id")
    card_batter = None
    for entry in inn.get("inningBatsmen") or []:
        player = entry.get("player") or {}
        if f"espn_{_id(player.get('objectId'))}" == striker_id:
            card_batter = entry
            break
    if card_batter is None or type(card_batter.get("runs")) is not int:
        return False
    striker_runs = sum(d.get("runs", {}).get("batter", 0)
                       for d in deliveries if d.get("batter_id") == striker_id)
    difference = commentary_final - score_runs
    if striker_runs - card_batter["runs"] != difference:
        return False
    cumulative_before = sum(d.get("runs", {}).get("total", 0) for d in deliveries[:-1])
    corrected = score_runs - cumulative_before
    old_total = runs.get("total")
    if (type(old_total) is not int or corrected < 0 or corrected >= old_total
            or old_total - corrected != difference):
        return False
    runs["batter"] = corrected
    runs["total"] = corrected
    final["boundary"] = None
    if normalization_notes is not None:
        normalization_notes.append({
            "source_ball_id": None,
            "field": "runs.total",
            "source_value": old_total,
            "normalized_value": corrected,
            "rule_id": "final_delivery_overshoot",
        })
    return True


def reconcile_scorecard_wickets(
    deliveries,
    inn,
    inn_num,
    id_map,
    player_map,
    players,
    dismissal_fielders_map,
    kind_map,
    normalization_notes=None,
):
    """Rebuild wicket events from the scorecard out-batter list when they disagree.

    The commentary delivery is used only to locate the ball (fowOvers, then
    ballOversActual, then the commentary event already naming the batter).
    The pass runs only when the current valid wicket count differs from the
    card out list, or an unrecognized dismissal kind is present; if any card
    out batter cannot be located the innings is left unchanged.
    """
    if not deliveries:
        return False
    outs = card_out_batters(inn, kind_map)
    score_wickets = inn.get("wickets")
    if score_wickets is None or score_wickets != len(outs):
        return False
    current = [wicket for delivery in deliveries for wicket in delivery.get("wickets") or []]
    valid_count = sum(1 for wicket in current
                      if str(wicket.get("kind") or "").strip().lower() not in NON_DISMISSAL_KINDS)
    if valid_count == len(outs):
        return False

    marker_index = {}
    for index, delivery in enumerate(deliveries):
        for key in (delivery.get("actual_delivery"), delivery.get("source_actual_delivery")):
            if key is not None:
                marker_index.setdefault(str(key), []).append(index)

    def locate(out):
        markers = []
        if out["fow_overs"] is not None:
            markers.append(out["fow_overs"])
        if out["ball_overs_actual"] is not None:
            markers.append(out["ball_overs_actual"])
        for marker in markers:
            candidates = marker_index.get(str(marker))
            if not candidates:
                try:
                    numeric = float(marker)
                except (TypeError, ValueError):
                    numeric = None
                if numeric is not None:
                    candidates = [
                        index for index, delivery in enumerate(deliveries)
                        if _marker_matches(delivery, numeric)
                    ]
            if not candidates:
                continue
            candidates = sorted(set(candidates))
            legal_candidates = [index for index in candidates if deliveries[index].get("is_legal")]
            if len(legal_candidates) == 1:
                return legal_candidates[0]
            return candidates[0]
        # Fall back to a commentary event already naming this batter.
        internal = out["internal_id"]
        pid = id_map.get(internal) if internal is not None else None
        if pid is None:
            player = {}
            for entry in inn.get("inningBatsmen") or []:
                if _id((entry.get("player") or {}).get("id")) == internal:
                    player = entry.get("player") or {}
                    break
            public = _id(player.get("objectId"))
            if public is not None and f"espn_{public}" in players:
                pid = f"espn_{public}"
        if pid is not None:
            for index, delivery in enumerate(deliveries):
                if any(wicket.get("player_out_id") == pid for wicket in delivery.get("wickets") or []):
                    return index
        return None

    located = []
    for out in outs:
        internal = out["internal_id"]
        pid = id_map.get(internal) if internal is not None else None
        if pid is None:
            player = {}
            for entry in inn.get("inningBatsmen") or []:
                if _id((entry.get("player") or {}).get("id")) == internal:
                    player = entry.get("player") or {}
                    break
            public = _id(player.get("objectId"))
            if public is not None and f"espn_{public}" in players:
                pid = f"espn_{public}"
        if pid is None or pid not in players:
            return False
        kind = out["kind"]
        if kind not in DISMISSAL_KINDS:
            return False
        index = locate(out)
        if index is None:
            return False
        if kind in STRIKER_DISMISSAL_KINDS and deliveries[index].get("batter_id") != pid:
            return False
        located.append((index, out, pid))

    # Replace only the dismissal events; any non-dismissal retirement event
    # stays on its delivery.
    for delivery in deliveries:
        delivery["wickets"] = [
            wicket for wicket in delivery.get("wickets") or []
            if str(wicket.get("kind") or "").strip().lower() in NON_DISMISSAL_KINDS
        ]
    for index, out, pid in located:
        delivery = deliveries[index]
        internal = out["internal_id"]
        out_info = player_map.get(internal) or {}
        kind = out["kind"]
        fielders = list(dismissal_fielders_map.get((inn_num, internal), []))
        if kind == "caught" and fielders and fielders[0].get("player_id") == delivery.get("bowler_id"):
            kind = "caught and bowled"
        delivery["wickets"].append({
            "player_out_id": pid,
            "player_out_name": out_info.get("name") or out.get("name"),
            "kind": kind,
            "fielders": fielders,
        })
    return True


def _marker_matches(delivery, numeric):
    for key in (delivery.get("actual_delivery"), delivery.get("source_actual_delivery")):
        try:
            if float(key) == numeric:
                return True
        except (TypeError, ValueError):
            continue
    return False
