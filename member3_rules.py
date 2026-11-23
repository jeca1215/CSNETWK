"""Member 3: game rules for the draft engine.

Resource trading (RESOURCE_QUERY/OFFER/BUY), build and Wonder-stage validation,
coins, card effects and chaining, the Public Log and tableaux, military + AGE_END,
the seven scoring categories, SCORE_REPORT and GAME_END.

Plugs into Member 2's engine through GameRulesInterface (draft_interfaces.py):
    DraftPeer(name, room, verbose, rules=Member3Rules())

Design in one paragraph: every peer keeps the SAME boards for ALL seats and
derives them only from public messages (ACTION_ANNOUNCE and AGE_END). Changes
are applied at the end of each turn (_flush), in seat order, so a turn's
affordability checks always use start-of-turn state and every peer agrees.
"""

import time
from collections import Counter, defaultdict

from board import Board, check_build, choose_build_payment, stage_affordable, DISCARD_COINS
from cards import Catalog
from draft_interfaces import GameRulesInterface, ResolveResult
from draft_protocol import (BUILD, DISCARD, ERROR, MALFORMED_MESSAGE, OUT_OF_PHASE,
                            WONDER_STAGE, ProtocolError, left_neighbor, right_neighbor,
                            slot_index)
from rules_protocol import (AGE_END, GAME_END, RESOURCE_BUY, RESOURCE_OFFER, RESOURCE_QUERY,
                            RULES_MESSAGE_NAMES, RULES_MESSAGE_TYPES, SCORE_FIELDS, SCORE_REPORT,
                            T_AGE_END_TIMEOUT, T_RESOURCE_TIMEOUT, T_SCORE_TIMEOUT,
                            make_age_end, make_game_end, make_resource_buy, make_resource_offer,
                            make_resource_query, make_score_report, parse_age_end,
                            parse_game_end, parse_resource_buy, parse_resource_offer,
                            parse_resource_query, parse_score_report)
from scoring import count_for, resolve_military, score_seat, winner_seat

AGE_MISMATCH = "AGE_MISMATCH"
SCORE_MISMATCH = "SCORE_MISMATCH"


class Member3Rules(GameRulesInterface):
    implemented = True
    TAG = "[MEMBER 3]"

    def __init__(self, clock=None, on_resource_timeout=None):
        self._clock = clock
        self.on_resource_timeout = on_resource_timeout   # Member 4 hook: (seat, detail)
        self.ctx = None

    # setup
    def attach(self, ctx):
        self.ctx = ctx
        self.clock = self._clock or getattr(ctx, "clock", None) or time.monotonic
        self.cat = Catalog(ctx.db)
        self.boards = {}
        for seat in range(ctx.num_players):
            if seat not in ctx.wonder_for_seat:
                raise ValueError("No Wonder board known for seat {}".format(seat))
            name, side = ctx.wonder_for_seat[seat]
            self.boards[seat] = Board(seat, name, side, self.cat)
        self.seat = ctx.my_seat
        self.records = defaultdict(dict)        # slot -> seat -> record (the Public Log)
        self.public_log = []                    # (age, turn, seat, announce) in apply order
        self.applied = 0                        # slots < applied are reflected in boards
        self.olympia_used = defaultdict(set)    # seat -> Ages whose free build is spent
        self.tokens = {s: [] for s in range(ctx.num_players)}
        self.shields_by_age = {}                # age -> seat -> computed shields
        self.age_end_rx = defaultdict(dict)     # age -> seat -> reported shields
        self.age_end_started = {}
        self.age_flagged = set()
        self.final = None                       # seat -> score dict, computed at game end
        self.score_rx = {}
        self.score_flagged = set()
        self.score_started = None
        self.game_end_rx = {}
        self.game_end_sent = False
        self.winner = None
        self._timeouts_reported = set()
        self._result = None
        self._trade = None
        self.offers_made = {}                   # (buyer seat, resource) -> (qty, price)
        self.buys_received = Counter()          # (buyer seat, resource) -> qty not yet matched
        self._warned = set()
        ctx.log("{} Rules active: trading, coins, effects, military and scoring "
                "(starting coins {}).".format(self.TAG, self.boards[self.seat].coins))

    def message_types(self):
        return RULES_MESSAGE_TYPES

    @property
    def game_over(self):
        return self.game_end_sent

    def log(self, text):
        self.ctx.log("{} {}".format(self.TAG, text))

    # helpers
    def live(self):
        return frozenset(self.ctx.live_seats())

    def neighbors(self, seat):
        live = self.live() | {seat}
        return left_neighbor(seat, live), right_neighbor(seat, live)

    def _boards_around(self, seat):
        l, r = self.neighbors(seat)
        return self.boards[seat], self.boards[l], self.boards[r], l, r

    def _free_ok(self, seat, age):
        return self.boards[seat].has_free_build() and age not in self.olympia_used[seat]

    def _violation(self, seat, code, detail):
        """Report a problem found while handling a message (not a return value)."""
        self.log("VIOLATION seat {} {}: {}".format(seat, code, detail))
        report = getattr(self.ctx, "report_violation", None)
        if callable(report):
            report(seat, code, detail)
        else:
            self.ctx.broadcast(ERROR, {"code": code, "offending_peer": seat, "detail": detail})

    def _warn_once(self, key, text):
        if key not in self._warned:
            self._warned.add(key)
            self.log(text)

    def _notify_timeout(self, barrier, missing):
        key = (barrier, tuple(sorted(missing)))
        if key in self._timeouts_reported:
            return
        self._timeouts_reported.add(key)
        self.log("TIMEOUT: {} barrier is missing seat(s) {}".format(barrier, sorted(missing)))
        liveness = getattr(self.ctx, "liveness", None)
        if liveness is not None:
            liveness.on_barrier_timeout(3, 6, barrier, frozenset(missing))

    # turn bookkeeping (Public Log -> boards)
    def _flush(self, upto):
        """Apply every fully-announced turn before slot index `upto`."""
        while self.applied < upto:
            self._apply_turn(self.applied)
            self.applied += 1

    def _apply_turn(self, idx):
        recs = self.records.get(idx, {})
        age, turn = idx // 6 + 1, idx % 6 + 1
        delta = Counter()
        gained = {}                                    # seat -> Effect built THIS turn
        for seat in sorted(recs):
            rec = recs[seat]
            a, board = rec["announce"], self.boards[seat]
            if a["action"] == BUILD:
                board.add_card(a["card_id"])
                gained[seat] = self.cat.card(a["card_id"]).effect
                delta[seat] -= a["cost_paid"]["coins"]
                for seller, coins in rec.get("income", {}).items():
                    delta[seller] += coins
                if rec.get("kind") == "FREE_BUILD":
                    self.olympia_used[seat].add(age)
            elif a["action"] == WONDER_STAGE:
                stage = board.next_stage()
                if stage is not None and stage.index == a["stage_index"]:
                    board.add_stage()
                    gained[seat] = stage.effect
                    for ability in stage.effect.unsupported:
                        self._warn_once(("ability", board.wonder, board.side, stage.index),
                                        "{} {} stage {}: special ability {} is not part of the "
                                        "RFC and is NOT implemented (VP/cost still apply)."
                                        .format(board.wonder, board.side, stage.index, ability))
            else:
                delta[seat] += DISCARD_COINS
            self.public_log.append((age, turn, seat, a))
        # Coins gained on building are counted after ALL of this turn's cards are down,
        # so "for each card on neighbours' boards" sees the same boards on every peer.
        live = sorted(self.live() | set(recs))
        for seat, effect in gained.items():
            delta[seat] += effect.coins
            for pc in effect.per_card:
                if pc.coins:
                    delta[seat] += pc.coins * count_for(pc, seat, self.boards, self.tokens, live)
        for seat, change in delta.items():
            self.boards[seat].coins = max(0, self.boards[seat].coins + change)

    # validation of public actions
    def _can_build(self, seat, card, age):
        me, left, right, _, _ = self._boards_around(seat)
        return choose_build_payment(card, me, left, right, self._free_ok(seat, age)) is not None

    def _can_stage(self, seat):
        me = self.boards[seat]
        return stage_affordable(me.next_stage(), me)

    def on_reveal(self, seat, age, turn, action, card_id):
        """RFC 7.9: a BUILD (or Wonder stage) that public information shows was
        unaffordable is a PROTOCOL_VIOLATION."""
        self._flush(slot_index(age, turn))
        if action == BUILD:
            if card_id not in self.cat:
                return MALFORMED_MESSAGE, "unknown card {!r}".format(card_id)
            if not self._can_build(seat, self.cat.card(card_id), age):
                return (MALFORMED_MESSAGE, "illegal BUILD of {} by seat {}: unaffordable or "
                                           "already built".format(card_id, seat))
        elif action == WONDER_STAGE and not self._can_stage(seat):
            return (MALFORMED_MESSAGE, "illegal WONDER_STAGE by seat {}: no next stage or its "
                                       "cost is not covered by own production".format(seat))
        return None

    def on_action_announce(self, seat, announce):
        age, turn = announce["age"], announce["turn"]
        idx = slot_index(age, turn)
        self._flush(idx)
        if seat in self.records[idx]:
            return None
        rec = {"announce": announce}
        self.records[idx][seat] = rec
        me, left, right, left_seat, right_seat = self._boards_around(seat)
        if announce["action"] == BUILD:
            if announce["card_id"] not in self.cat:
                return MALFORMED_MESSAGE, "unknown card {!r}".format(announce["card_id"])
            card = self.cat.card(announce["card_id"])
            res = check_build(card, announce["cost_paid"], me, left, right, left_seat, right_seat,
                              self._free_ok(seat, age))
            if not res.ok:
                return MALFORMED_MESSAGE, "illegal BUILD by seat {}: {}".format(seat, res.reason)
            rec["kind"], rec["income"] = res.kind, res.income
            if self.seat in res.income:                 # we were the seller: match the BUYs
                for item in announce["cost_paid"]["resources_bought"]:
                    if item["from_seat"] == self.seat:
                        key = (seat, item["resource"])
                        if self.buys_received[key] < item["qty"]:
                            return (MALFORMED_MESSAGE, "seat {} announced buying {} {} from "
                                    "us but sent no matching RESOURCE_BUY".format(
                                        seat, item["qty"], item["resource"]))
                        self.buys_received[key] -= item["qty"]
        elif announce["action"] == WONDER_STAGE:
            stage = me.next_stage()
            if stage is None or stage.index != announce["stage_index"]:
                return MALFORMED_MESSAGE, "seat {} announced Wonder stage {} but its next stage " \
                                          "is {}".format(seat, announce["stage_index"],
                                                         None if stage is None else stage.index)
            if not stage_affordable(stage, me):
                return MALFORMED_MESSAGE, "seat {} cannot pay for Wonder stage {}".format(
                    seat, stage.index)
        return None

    # before card_commit
    def legal_actions(self, age, turn, hand):
        self._flush(slot_index(age, turn))
        me = self.boards[self.seat]
        self.log("Age {} Turn {}: coins={} built={} stages={}/{} produces: {}".format(
            age, turn, me.coins, len(me.built), me.stages_built, len(me.stages),
            me.production_text()))
        stage_ok = self._can_stage(self.seat)
        builds, stages, discards, seen = [], [], [], set()
        for card_id in hand:
            if card_id in seen:
                continue
            seen.add(card_id)
            if self._can_build(self.seat, self.cat.card(card_id), age):
                builds.append((card_id, BUILD))
            if stage_ok:
                stages.append((card_id, WONDER_STAGE))
            discards.append((card_id, DISCARD))        # always legal
        return builds + stages + discards

    def on_turn6_set_aside(self, age, card_id):
        pass                                           # never transmitted (RFC 7.8 step 6)

    # resolve (private): trading
    def begin_resolve(self, age, turn, card_id, action):
        self._result, self._trade = None, None
        me = self.boards[self.seat]
        if action == DISCARD:
            self._result = ResolveResult(DISCARD)
        elif action == WONDER_STAGE:
            self._result = ResolveResult(WONDER_STAGE, stage_index=me.stages_built + 1)
        else:
            self._age = age
            self._start_build(self.cat.card(card_id), set())

    def _start_build(self, card, exclude):
        me, left, right, left_seat, right_seat = self._boards_around(self.seat)
        pay = choose_build_payment(card, me, left, right, self._free_ok(self.seat, self._age),
                                   frozenset(exclude))
        if pay is None:
            self.log("Cannot pay for {} (neighbour(s) unavailable): BUILD becomes DISCARD "
                     "(RFC 7.9).".format(card.card_id))
            self._result, self._trade = ResolveResult(DISCARD), None
        elif pay.kind != "PAID" or not pay.plan.purchases:
            cost = pay.cost_paid or {"coins": pay.plan.total_coins, "resources_bought": []}
            self.log("BUILD {}: {} (coins paid {}).".format(card.card_id, pay.kind, cost["coins"]))
            self._result, self._trade = ResolveResult(BUILD, cost), None
        else:
            seats = {"L": left_seat, "R": right_seat}
            self._trade = {"card": card, "plan": pay.plan, "exclude": set(exclude), "seats": seats,
                           "waiting": {}}
            now = self.clock()
            for p in pay.plan.purchases:
                key = (p["side"], p["resource"])
                self._trade["waiting"][key] = {"seat": seats[p["side"]], "qty": p["qty"],
                                               "sent": now, "retried": False, "offer": None}
                self.ctx.send_to_seat(seats[p["side"]], RESOURCE_QUERY,
                                      make_resource_query(p["resource"], p["qty"]))
                self.log("RESOURCE_QUERY {} x{} -> seat {}".format(p["resource"], p["qty"],
                                                                    seats[p["side"]]))

    def poll_resolve(self):
        self._advance_trade()
        result, self._result = self._result, None
        return result

    def _advance_trade(self):
        t = self._trade
        if t is None:
            return
        now, silent = self.clock(), set()
        for key, w in t["waiting"].items():
            if w["offer"] is None and now - w["sent"] >= T_RESOURCE_TIMEOUT:
                if not w["retried"]:                    # RFC 7.9: re-send ONCE
                    w["retried"], w["sent"] = True, now
                    self.ctx.send_to_seat(w["seat"], RESOURCE_QUERY,
                                          make_resource_query(key[1], w["qty"]))
                    self.log("RESOURCE_QUERY re-sent to seat {} (no offer in {}s)".format(
                        w["seat"], T_RESOURCE_TIMEOUT))
                else:
                    silent.add(key[0])
        if silent:
            for side in silent:
                self._report_resource_timeout(t["seats"][side])
            self._replan(t["exclude"] | silent)
        elif all(w["offer"] is not None for w in t["waiting"].values()):
            self._complete_trade()

    def _report_resource_timeout(self, seat):
        detail = "no RESOURCE_OFFER from seat {} after a re-query".format(seat)
        self.log("TIMEOUT: " + detail)
        if self.on_resource_timeout is not None:
            self.on_resource_timeout(seat, detail)
        else:
            liveness = getattr(self.ctx, "liveness", None)
            hook = getattr(liveness, "on_resource_timeout", None)
            if hook is not None:
                hook(seat, detail)
            else:
                self.log("[MEMBER 4 PENDING] resource-timeout incident/corroboration not wired.")

    def _replan(self, exclude):
        card = self._trade["card"]
        self._trade = None
        self._start_build(card, exclude)

    def _complete_trade(self):
        t = self._trade
        bought, spent = [], t["plan"].card_coins
        for (side, res), w in sorted(t["waiting"].items()):
            qty_avail, price = w["offer"]
            coins = w["qty"] * price
            spent += coins
            self.ctx.send_to_seat(w["seat"], RESOURCE_BUY, make_resource_buy(res, w["qty"], coins))
            bought.append({"from_seat": w["seat"], "resource": res, "qty": w["qty"]})
            self.log("RESOURCE_BUY {} x{} for {} coins -> seat {}".format(res, w["qty"], coins,
                                                                          w["seat"]))
        self._result = ResolveResult(BUILD, {"coins": spent, "resources_bought": bought})
        self._trade = None

    # messages 0x0E - 0x13
    def on_message(self, sender_seat, msg_type, payload):
        name = RULES_MESSAGE_NAMES.get(msg_type, hex(msg_type))
        if sender_seat is None or sender_seat not in self.boards or sender_seat == self.seat:
            self.log("Dropped {} from unknown seat {}".format(name, sender_seat))
            return
        try:
            if msg_type == RESOURCE_QUERY:
                self._on_query(sender_seat, parse_resource_query(payload))
            elif msg_type == RESOURCE_OFFER:
                self._on_offer(sender_seat, parse_resource_offer(payload))
            elif msg_type == RESOURCE_BUY:
                self._on_buy(sender_seat, parse_resource_buy(payload))
            elif msg_type == AGE_END:
                self._on_age_end(sender_seat, parse_age_end(payload))
            elif msg_type == SCORE_REPORT:
                self._on_score_report(sender_seat, parse_score_report(payload))
            elif msg_type == GAME_END:
                self._on_game_end(sender_seat, parse_game_end(payload))
            else:
                self.log("Ignored message type 0x{:02x}".format(msg_type))
        except ProtocolError as err:
            self._violation(sender_seat, err.code, "{}: {}".format(name, err.detail))

    def _on_query(self, sender, msg):
        """We are the SELLER. RFC 7.9: always reply; price depends on the BUYER's discounts."""
        buyer_left, buyer_right = self.neighbors(sender)
        if buyer_left == self.seat:
            direction = "L"
        elif buyer_right == self.seat:
            direction = "R"
        else:
            self._violation(sender, OUT_OF_PHASE, "RESOURCE_QUERY from a non-neighbour")
            return
        available = sum(1 for opts in self.boards[self.seat].slots(sellable_only=True)
                        if msg["resource"] in opts)
        price = self.boards[sender].price(msg["resource"], direction)
        self.offers_made[(sender, msg["resource"])] = (available, price)
        self.ctx.send_to_seat(sender, RESOURCE_OFFER,
                              make_resource_offer(msg["resource"], available, price))
        self.log("RESOURCE_OFFER {} qty={} price={} -> seat {}".format(msg["resource"], available,
                                                                       price, sender))

    def _on_offer(self, sender, msg):
        t = self._trade
        key = None
        if t is not None:
            for k, w in t["waiting"].items():
                if w["seat"] == sender and k[1] == msg["resource"] and w["offer"] is None:
                    key = k
        if key is None:
            self.log("Ignored stale RESOURCE_OFFER from seat {}".format(sender))
            return
        w, side = t["waiting"][key], key[0]
        expected = self.boards[self.seat].price(msg["resource"], side)
        if msg["qty_available"] < w["qty"] or msg["price_per_unit"] != expected:
            self._violation(sender, MALFORMED_MESSAGE,
                            "RESOURCE_OFFER {} qty={} price={} but we need {} at {}".format(
                                msg["resource"], msg["qty_available"], msg["price_per_unit"],
                                w["qty"], expected))
            self._replan(t["exclude"] | {side})
            return
        w["offer"] = (msg["qty_available"], msg["price_per_unit"])

    def _on_buy(self, sender, msg):
        offered = self.offers_made.get((sender, msg["resource"]))
        if (offered is None or msg["qty"] > offered[0]
                or msg["coins"] != msg["qty"] * offered[1]):
            self._violation(sender, MALFORMED_MESSAGE,
                            "RESOURCE_BUY {} x{} for {} does not match our offer {}".format(
                                msg["resource"], msg["qty"], msg["coins"], offered))
            return
        self.buys_received[(sender, msg["resource"])] += msg["qty"]
        self.log("RESOURCE_BUY accepted: seat {} bought {} x{} for {} coins (RFC 7.9: "
                 "never refused)".format(sender, msg["resource"], msg["qty"], msg["coins"]))

    # end of age: military
    def begin_age_end(self, age):
        self._flush(age * 6)
        live = sorted(self.live())
        shields = {s: self.boards[s].shields() for s in live}
        self.shields_by_age[age] = shields
        won = resolve_military(age, shields, live)
        for seat, tokens in won.items():
            self.tokens[seat].extend(tokens)
        self.log("Age {} military: shields {} -> tokens {}".format(age, shields, won))
        self.age_end_rx[age][self.seat] = shields[self.seat]
        self.age_end_started[age] = self.clock()
        self.ctx.broadcast(AGE_END, make_age_end(age, shields[self.seat]))
        self._verify_age_end(age)

    def _on_age_end(self, sender, msg):
        self.age_end_rx[msg["age"]][sender] = msg["shields"]
        self._verify_age_end(msg["age"])

    def _verify_age_end(self, age):
        computed = self.shields_by_age.get(age)
        if computed is None:
            return                                      # report arrived early; verify later
        for seat, reported in self.age_end_rx[age].items():
            if (seat != self.seat and seat in computed and reported != computed[seat]
                    and (age, seat) not in self.age_flagged):
                self.age_flagged.add((age, seat))
                self._violation(seat, AGE_MISMATCH,
                                "AGE_END age {} claims {} shields; Public Log says {}".format(
                                    age, reported, computed[seat]))

    def age_end_complete(self, age):
        self.tick()
        return self.live() <= set(self.age_end_rx[age])

    # end of game: scoring
    def begin_game_end(self):
        self._flush(18)
        live = sorted(self.live())
        self.final = {s: score_seat(s, self.boards, self.tokens, live) for s in live}
        mine = self.final[self.seat]
        self.score_rx[self.seat] = make_score_report(mine)
        self.score_started = self.clock()
        self.log("Final score (me): " + ", ".join("{}={}".format(f, mine[f])
                                                  for f in SCORE_FIELDS + ("total",)))
        self.ctx.broadcast(SCORE_REPORT, self.score_rx[self.seat])
        self._check_scores()

    def _on_score_report(self, sender, msg):
        self.score_rx[sender] = msg
        self._check_scores()

    def _check_scores(self):
        if self.final is None:
            return                                      # reports that arrive early wait here
        for seat, report in self.score_rx.items():
            if seat in self.score_flagged or seat not in self.final:
                continue
            mine = self.final[seat]
            diffs = {f: (report[f], mine[f]) for f in SCORE_FIELDS + ("total",)
                     if report[f] != mine[f]}
            if diffs:
                self.score_flagged.add(seat)
                self._violation(seat, SCORE_MISMATCH,
                                "SCORE_REPORT differs from the Public Log (reported, computed): "
                                "{}".format(diffs))
        live = self.live()
        if (self.game_end_sent or self.score_flagged
                or not live <= set(self.score_rx) or self.seat not in self.score_rx):
            return
        self.winner = winner_seat({s: self.final[s] for s in live})
        rows = [{"seat": s, "total": self.final[s]["total"], "coins": self.final[s]["coins"]}
                for s in sorted(live)]
        self.game_end_sent = True
        self.ctx.broadcast(GAME_END, make_game_end(self.winner, rows))     # exactly once
        self.log("GAME_END: winner seat {}. Final scores: {}".format(
            self.winner, [(r["seat"], r["total"], r["coins"]) for r in rows]))

    def _on_game_end(self, sender, msg):
        self.game_end_rx[sender] = msg
        if self.final is None:
            return
        live = self.live()
        mine = {s: self.final[s] for s in live if s in self.final}
        rows = {r["seat"]: r for r in msg["final_scores"]}
        if (msg["winner_seat"] != winner_seat(mine)
                or any(s not in rows or rows[s]["total"] != mine[s]["total"] for s in mine)):
            self._violation(sender, SCORE_MISMATCH, "GAME_END disagrees with our computed result")

    def tick(self):
        """Timeouts. Called from age_end_complete and poll_resolve by the engine, and
        every loop by play.py (the engine no longer ticks after the draft completes)."""
        now = self.clock()
        for age, started in self.age_end_started.items():
            missing = self.live() - set(self.age_end_rx[age])
            if missing and now - started >= T_AGE_END_TIMEOUT:
                self._notify_timeout("AGE_END", missing)
        if self.score_started is not None and not self.game_end_sent:
            missing = self.live() - set(self.score_rx)
            if missing and now - self.score_started >= T_SCORE_TIMEOUT:
                self._notify_timeout("SCORE_REPORT", missing)
            self._check_scores()      # a seat dropped by Member 4 may unblock GAME_END
