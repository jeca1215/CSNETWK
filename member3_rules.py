"""Member 3: the game rules for the draft engine.

Covers resource trading, building and Wonder-stage checks, coins, card effects,
the Public Log, military + AGE_END, scoring, SCORE_REPORT and GAME_END.

It plugs into Member 2's engine through GameRulesInterface:
    DraftPeer(name, room, verbose, rules=Member3Rules())

Main idea: every peer keeps the SAME boards for ALL seats, built only from
public messages (ACTION_ANNOUNCE and AGE_END). A turn's changes are applied
once the turn is over (see _flush), so everyone checks the next turn against
the same state.
"""

import time
from collections import defaultdict

from board import Board, check_build, choose_build_payment, stage_affordable, DISCARD_COINS
from cards import Catalog
from draft_interfaces import GameRulesInterface, ResolveResult
from draft_protocol import (BUILD, DISCARD, ERROR, MALFORMED_MESSAGE, OUT_OF_PHASE,
                            WONDER_STAGE, ProtocolError, left_neighbor, right_neighbor,
                            slot_index)
from rules_protocol import (AGE_END, AGE_MISMATCH, GAME_END, MIN_PLAYERS, SCORE_MISMATCH, RESOURCE_BUY, RESOURCE_OFFER, RESOURCE_QUERY,
                            RULES_MESSAGE_NAMES, RULES_MESSAGE_TYPES, SCORE_FIELDS, SCORE_REPORT,
                            T_AGE_END_TIMEOUT, T_RESOURCE_TIMEOUT, T_SCORE_TIMEOUT,
                            make_age_end, make_game_end, make_resource_buy, make_resource_offer,
                            make_resource_query, make_score_report, parse_age_end,
                            parse_game_end, parse_resource_buy, parse_resource_offer,
                            parse_resource_query, parse_score_report)
from scoring import count_for, resolve_military, score_seat, winner_seat


class Member3Rules(GameRulesInterface):
    implemented = True
    TAG = "[MEMBER 3]"

    def __init__(self, clock=None, on_resource_timeout=None):
        self._clock = clock
        self.on_resource_timeout = on_resource_timeout   # Member 4 can use this: (seat, detail)
        self.ctx = None
        # play.py asks game_over while we are still in the lobby, before attach() runs
        self.game_end_sent = False

    # ------------------------------------------------------------------
    # setup
    # ------------------------------------------------------------------
    def attach(self, ctx):
        self.ctx = ctx
        self.clock = self._clock or getattr(ctx, "clock", None) or time.monotonic
        self.cat = Catalog(ctx.db)
        self.seat = ctx.my_seat

        self.boards = {}
        for seat in range(ctx.num_players):
            if seat not in ctx.wonder_for_seat:
                raise ValueError("No Wonder board known for seat " + str(seat))
            name, side = ctx.wonder_for_seat[seat]
            self.boards[seat] = Board(seat, name, side, self.cat)

        self.records = defaultdict(dict)       # slot number -> seat -> record (the Public Log)
        self.public_log = []                   # (age, turn, seat, announce) once applied
        self.applied = 0                       # slots before this number are in the boards
        self.olympia_used = defaultdict(set)   # seat -> Ages where the free build is used up
        self.tokens = {}                       # seat -> military tokens
        for seat in range(ctx.num_players):
            self.tokens[seat] = []

        self.shields_by_age = {}               # age -> seat -> shields we computed
        self.age_end_rx = defaultdict(dict)    # age -> seat -> shields they reported
        self.age_end_started = {}
        self.age_flagged = set()

        self.final = None                      # seat -> scores, filled in at game end
        self.score_rx = {}
        self.score_flagged = set()
        self.final_live = ()                   # the seats our final scores were computed for
        self._last_resend = -1e9
        self.disputes = {}                     # seat -> time we found its SCORE_REPORT wrong
        self.game_end_flagged = set()
        self.score_started = None
        self.game_end_rx = {}
        self.game_end_sent = False
        self.winner = None

        self._timeouts_reported = set()
        self._result = None                    # answer for poll_resolve
        self._trade = None                     # trade in progress
        self._age = 1
        self.offers_made = {}                  # (buyer, resource) -> (qty, price) we offered
        self.buys_received = defaultdict(int)  # (buyer, resource) -> units bought from us
        self._warned = set()

        ctx.log("{} Rules active: trading, coins, effects, military and scoring "
                "(starting coins {}).".format(self.TAG, self.boards[self.seat].coins))

    def message_types(self):
        return RULES_MESSAGE_TYPES

    @property
    def game_over(self):
        return self.game_end_sent

    # ------------------------------------------------------------------
    # small helpers
    # ------------------------------------------------------------------
    def log(self, text):
        self.ctx.log("{} {}".format(self.TAG, text))

    def live(self):
        return frozenset(self.ctx.live_seats())

    def neighbors(self, seat):
        """(left seat, right seat), skipping disconnected seats."""
        live = self.live() | {seat}
        return left_neighbor(seat, live), right_neighbor(seat, live)

    def boards_around(self, seat):
        """(my board, left board, right board, left seat, right seat)"""
        left_seat, right_seat = self.neighbors(seat)
        return self.boards[seat], self.boards[left_seat], self.boards[right_seat], left_seat, right_seat

    def free_ok(self, seat, age):
        """Can this seat use the Olympia free build in this Age?"""
        return self.boards[seat].has_free_build() and age not in self.olympia_used[seat]

    def report_problem(self, seat, code, detail):
        """Used when a problem is found while handling a message."""
        self.log("VIOLATION seat {} {}: {}".format(seat, code, detail))
        report = getattr(self.ctx, "report_violation", None)
        if report is not None:
            report(seat, code, detail)
        else:
            self.ctx.broadcast(ERROR, {"code": code, "offending_peer": seat, "detail": detail})

    def warn_once(self, key, text):
        if key not in self._warned:
            self._warned.add(key)
            self.log(text)

    def notify_timeout(self, barrier, missing):
        key = (barrier, tuple(sorted(missing)))
        if key in self._timeouts_reported:
            return
        self._timeouts_reported.add(key)
        self.log("TIMEOUT: {} is still missing seat(s) {}".format(barrier, sorted(missing)))
        liveness = getattr(self.ctx, "liveness", None)
        if liveness is not None:
            liveness.on_barrier_timeout(3, 6, barrier, frozenset(missing))

    # ------------------------------------------------------------------
    # applying finished turns to the boards
    # ------------------------------------------------------------------
    def _flush(self, upto):
        """Apply every finished turn before slot number `upto`."""
        while self.applied < upto:
            self._apply_turn(self.applied)
            self.applied += 1

    def _apply_turn(self, idx):
        records = self.records.get(idx, {})
        age = idx // 6 + 1
        turn = idx % 6 + 1
        change = {}       # seat -> coins gained or lost this turn
        gained = {}       # seat -> effect of what they built this turn

        def add_coins(seat, amount):
            change[seat] = change.get(seat, 0) + amount

        for seat in sorted(records):
            record = records[seat]
            announce = record["announce"]
            board = self.boards[seat]

            if announce["action"] == BUILD:
                board.add_card(announce["card_id"])
                gained[seat] = self.cat.card(announce["card_id"]).effect
                add_coins(seat, -announce["cost_paid"]["coins"])
                for seller in record.get("income", {}):
                    add_coins(seller, record["income"][seller])
                if record.get("kind") == "FREE_BUILD":
                    self.olympia_used[seat].add(age)

            elif announce["action"] == WONDER_STAGE:
                stage = board.next_stage()
                if stage is not None and stage.index == announce["stage_index"]:
                    board.add_stage()
                    gained[seat] = stage.effect
                    for ability in stage.effect.unsupported:
                        self.warn_once(("ability", board.wonder, board.side, stage.index),
                                       "{} {} stage {}: special ability {} is not in the RFC "
                                       "and is NOT implemented (VP and cost still count)."
                                       .format(board.wonder, board.side, stage.index, ability))

            else:    # DISCARD
                add_coins(seat, DISCARD_COINS)

            self.public_log.append((age, turn, seat, announce))

        # Coins for building are counted after ALL cards of the turn are placed,
        # so "for each card on a neighbour" gives the same answer on every peer.
        live = sorted(self.live() | set(records))
        for seat in gained:
            effect = gained[seat]
            add_coins(seat, effect.coins)
            for per_card in effect.per_card:
                if per_card.coins:
                    count = count_for(per_card, seat, self.boards, self.tokens, live)
                    add_coins(seat, per_card.coins * count)

        for seat in change:
            board = self.boards[seat]
            board.coins = max(0, board.coins + change[seat])

    # ------------------------------------------------------------------
    # checking other players' moves
    # ------------------------------------------------------------------
    def _can_build(self, seat, card, age):
        me, left, right, left_seat, right_seat = self.boards_around(seat)
        payment = choose_build_payment(card, me, left, right, self.free_ok(seat, age))
        return payment is not None

    def _can_stage(self, seat):
        me = self.boards[seat]
        return stage_affordable(me.next_stage(), me)

    def on_reveal(self, seat, age, turn, action, card_id):
        """RFC 7.9: if public information shows a BUILD could not be paid for,
        that is a protocol violation."""
        self._flush(slot_index(age, turn))
        if action == BUILD:
            if card_id not in self.cat:
                return MALFORMED_MESSAGE, "unknown card " + repr(card_id)
            if not self._can_build(seat, self.cat.card(card_id), age):
                return (MALFORMED_MESSAGE, "illegal BUILD of {} by seat {}: not affordable "
                                           "or already built".format(card_id, seat))
        elif action == WONDER_STAGE:
            if not self._can_stage(seat):
                return (MALFORMED_MESSAGE, "illegal WONDER_STAGE by seat {}: no next stage "
                                           "or its cost is not covered".format(seat))
        return None

    def on_action_announce(self, seat, announce):
        age = announce["age"]
        turn = announce["turn"]
        idx = slot_index(age, turn)
        self._flush(idx)

        if seat in self.records[idx]:
            return None                       # already have this seat's announce
        record = {"announce": announce}
        self.records[idx][seat] = record

        me, left, right, left_seat, right_seat = self.boards_around(seat)

        if announce["action"] == BUILD:
            if announce["card_id"] not in self.cat:
                return MALFORMED_MESSAGE, "unknown card " + repr(announce["card_id"])
            card = self.cat.card(announce["card_id"])
            result = check_build(card, announce["cost_paid"], me, left, right,
                                 left_seat, right_seat, self.free_ok(seat, age))
            if not result.ok:
                return MALFORMED_MESSAGE, "illegal BUILD by seat {}: {}".format(seat, result.reason)
            record["kind"] = result.kind
            record["income"] = result.income

            # If we are the seller, we must have received a matching RESOURCE_BUY
            if self.seat in result.income:
                for item in announce["cost_paid"]["resources_bought"]:
                    if item["from_seat"] == self.seat:
                        key = (seat, item["resource"])
                        if self.buys_received[key] < item["qty"]:
                            return (MALFORMED_MESSAGE, "seat {} says it bought {} {} from us "
                                    "but sent no matching RESOURCE_BUY".format(
                                        seat, item["qty"], item["resource"]))
                        self.buys_received[key] -= item["qty"]

        elif announce["action"] == WONDER_STAGE:
            stage = me.next_stage()
            if stage is None or stage.index != announce["stage_index"]:
                return (MALFORMED_MESSAGE, "seat {} announced Wonder stage {} which is not "
                                           "its next stage".format(seat, announce["stage_index"]))
            if not stage_affordable(stage, me):
                return MALFORMED_MESSAGE, "seat {} cannot pay for Wonder stage {}".format(
                    seat, stage.index)
        return None

    # ------------------------------------------------------------------
    # before CARD_COMMIT: what can I do?
    # ------------------------------------------------------------------
    def legal_actions(self, age, turn, hand):
        self._flush(slot_index(age, turn))
        me = self.boards[self.seat]
        self.log("Age {} Turn {}: coins={} built={} stages={}/{} produces: {}".format(
            age, turn, me.coins, len(me.built), me.stages_built, len(me.stages),
            me.production_text()))

        stage_ok = self._can_stage(self.seat)
        builds = []
        stages = []
        discards = []
        seen = []
        for card_id in hand:
            if card_id in seen:
                continue
            seen.append(card_id)
            if self._can_build(self.seat, self.cat.card(card_id), age):
                builds.append((card_id, BUILD))
            if stage_ok:
                stages.append((card_id, WONDER_STAGE))
            discards.append((card_id, DISCARD))     # always allowed
        # BUILD first so --auto bots actually play cards
        return builds + stages + discards

    def on_turn6_set_aside(self, age, card_id):
        pass      # nothing is sent about this card (RFC 7.8 step 6)

    # ------------------------------------------------------------------
    # RESOLVE: paying for my own card (trading)
    # ------------------------------------------------------------------
    def begin_resolve(self, age, turn, card_id, action):
        self._result = None
        self._trade = None
        me = self.boards[self.seat]
        if action == DISCARD:
            self._result = ResolveResult(DISCARD)
        elif action == WONDER_STAGE:
            self._result = ResolveResult(WONDER_STAGE, stage_index=me.stages_built + 1)
        else:
            self._age = age
            self._start_build(self.cat.card(card_id), set())

    def _start_build(self, card, exclude):
        me, left, right, left_seat, right_seat = self.boards_around(self.seat)
        payment = choose_build_payment(card, me, left, right,
                                       self.free_ok(self.seat, self._age), exclude)

        if payment is None:
            self.log("Cannot pay for {}: BUILD becomes DISCARD (RFC 7.9).".format(card.card_id))
            self._result = ResolveResult(DISCARD)
            self._trade = None
        elif payment.kind != "PAID" or len(payment.plan.purchases) == 0:
            if payment.cost_paid is not None:
                cost = payment.cost_paid
            else:
                cost = {"coins": payment.plan.total_coins, "resources_bought": []}
            self.log("BUILD {}: {} (coins paid {}).".format(card.card_id, payment.kind, cost["coins"]))
            self._result = ResolveResult(BUILD, cost)
            self._trade = None
        else:
            seats = {"L": left_seat, "R": right_seat}
            self._trade = {"card": card, "plan": payment.plan, "exclude": set(exclude),
                           "seats": seats, "waiting": {}}
            now = self.clock()
            for purchase in payment.plan.purchases:
                key = (purchase["side"], purchase["resource"])
                seller = seats[purchase["side"]]
                self._trade["waiting"][key] = {"seat": seller, "qty": purchase["qty"],
                                               "sent": now, "retried": False, "offer": None}
                self.ctx.send_to_seat(seller, RESOURCE_QUERY,
                                      make_resource_query(purchase["resource"], purchase["qty"]))
                self.log("RESOURCE_QUERY {} x{} -> seat {}".format(
                    purchase["resource"], purchase["qty"], seller))

    def poll_resolve(self):
        self._advance_trade()
        result = self._result
        self._result = None
        return result

    def _advance_trade(self):
        trade = self._trade
        if trade is None:
            return
        now = self.clock()
        silent_sides = set()

        for key in trade["waiting"]:
            waiting = trade["waiting"][key]
            if waiting["offer"] is None and now - waiting["sent"] >= T_RESOURCE_TIMEOUT:
                if not waiting["retried"]:
                    # RFC 7.9: ask once more before giving up on this neighbour
                    waiting["retried"] = True
                    waiting["sent"] = now
                    self.ctx.send_to_seat(waiting["seat"], RESOURCE_QUERY,
                                          make_resource_query(key[1], waiting["qty"]))
                    self.log("RESOURCE_QUERY sent again to seat {} (no offer after {}s)".format(
                        waiting["seat"], T_RESOURCE_TIMEOUT))
                else:
                    silent_sides.add(key[0])

        if silent_sides:
            for side in silent_sides:
                self._report_resource_timeout(trade["seats"][side])
            self._replan(trade["exclude"] | silent_sides)
            return

        all_offers_in = True
        for key in trade["waiting"]:
            if trade["waiting"][key]["offer"] is None:
                all_offers_in = False
        if all_offers_in:
            self._complete_trade()

    def _report_resource_timeout(self, seat):
        detail = "no RESOURCE_OFFER from seat {} after asking twice".format(seat)
        self.log("TIMEOUT: " + detail)
        if self.on_resource_timeout is not None:
            self.on_resource_timeout(seat, detail)
            return
        liveness = getattr(self.ctx, "liveness", None)
        hook = getattr(liveness, "on_resource_timeout", None)
        if hook is not None:
            hook(seat, detail)
        else:
            self.log("[MEMBER 4 PENDING] resource-timeout incident is not wired up yet.")

    def _replan(self, exclude):
        card = self._trade["card"]
        self._trade = None
        self._start_build(card, exclude)

    def _complete_trade(self):
        trade = self._trade
        bought = []
        spent = trade["plan"].card_coins
        for key in sorted(trade["waiting"]):
            waiting = trade["waiting"][key]
            price = waiting["offer"][1]
            coins = waiting["qty"] * price
            spent += coins
            self.ctx.send_to_seat(waiting["seat"], RESOURCE_BUY,
                                  make_resource_buy(key[1], waiting["qty"], coins))
            bought.append({"from_seat": waiting["seat"], "resource": key[1], "qty": waiting["qty"]})
            self.log("RESOURCE_BUY {} x{} for {} coins -> seat {}".format(
                key[1], waiting["qty"], coins, waiting["seat"]))
        self._result = ResolveResult(BUILD, {"coins": spent, "resources_bought": bought})
        self._trade = None

    # ------------------------------------------------------------------
    # receiving messages 0x0E - 0x13
    # ------------------------------------------------------------------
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
                try:
                    report = parse_score_report(payload)
                except ProtocolError as error:
                    self._on_unusable_score_report(sender_seat, error)
                    return
                self._on_score_report(sender_seat, report)
            elif msg_type == GAME_END:
                self._on_game_end(sender_seat, parse_game_end(payload))
            else:
                self.log("Ignored message type 0x{:02x}".format(msg_type))
        except ProtocolError as error:
            self.report_problem(sender_seat, error.code, name + ": " + error.detail)

    def _on_query(self, sender, msg):
        """We are the SELLER. RFC 7.9: always answer. The price depends on
        the BUYER's discounts, not ours."""
        buyer_left, buyer_right = self.neighbors(sender)
        if buyer_left == self.seat:
            direction = "L"
        elif buyer_right == self.seat:
            direction = "R"
        else:
            self.report_problem(sender, OUT_OF_PHASE, "RESOURCE_QUERY from a non-neighbour")
            return

        available = 0
        for slot in self.boards[self.seat].slots(sellable_only=True):
            if msg["resource"] in slot:
                available += 1
        price = self.boards[sender].price(msg["resource"], direction)

        self.offers_made[(sender, msg["resource"])] = (available, price)
        self.ctx.send_to_seat(sender, RESOURCE_OFFER,
                              make_resource_offer(msg["resource"], available, price))
        self.log("RESOURCE_OFFER {} qty={} price={} -> seat {}".format(
            msg["resource"], available, price, sender))

    def _on_offer(self, sender, msg):
        trade = self._trade
        found = None
        if trade is not None:
            for key in trade["waiting"]:
                waiting = trade["waiting"][key]
                if (waiting["seat"] == sender and key[1] == msg["resource"]
                        and waiting["offer"] is None):
                    found = key
        if found is None:
            self.log("Ignored a RESOURCE_OFFER from seat {} we were not waiting for".format(sender))
            return

        waiting = trade["waiting"][found]
        side = found[0]
        expected_price = self.boards[self.seat].price(msg["resource"], side)
        if msg["qty_available"] < waiting["qty"] or msg["price_per_unit"] != expected_price:
            self.report_problem(sender, MALFORMED_MESSAGE,
                                "RESOURCE_OFFER {} qty={} price={} but we need {} at price {}".format(
                                    msg["resource"], msg["qty_available"], msg["price_per_unit"],
                                    waiting["qty"], expected_price))
            self._replan(trade["exclude"] | {side})
            return
        waiting["offer"] = (msg["qty_available"], msg["price_per_unit"])

    def _on_buy(self, sender, msg):
        offered = self.offers_made.get((sender, msg["resource"]))
        if (offered is None or msg["qty"] > offered[0]
                or msg["coins"] != msg["qty"] * offered[1]):
            self.report_problem(sender, MALFORMED_MESSAGE,
                                "RESOURCE_BUY {} x{} for {} does not match our offer {}".format(
                                    msg["resource"], msg["qty"], msg["coins"], offered))
            return
        self.buys_received[(sender, msg["resource"])] += msg["qty"]
        self.log("RESOURCE_BUY accepted: seat {} bought {} x{} for {} coins (never refused, "
                 "RFC 7.9)".format(sender, msg["resource"], msg["qty"], msg["coins"]))

    # ------------------------------------------------------------------
    # end of an Age: military
    # ------------------------------------------------------------------
    def begin_age_end(self, age):
        self._flush(age * 6)
        live = sorted(self.live())
        shields = {}
        for seat in live:
            shields[seat] = self.boards[seat].shields()
        self.shields_by_age[age] = shields

        won = resolve_military(age, shields, live)
        for seat in won:
            self.tokens[seat].extend(won[seat])
        self.log("Age {} military: shields {} -> tokens {}".format(age, shields, won))

        self.age_end_rx[age][self.seat] = shields[self.seat]
        self.age_end_started[age] = self.clock()
        self.ctx.broadcast(AGE_END, make_age_end(age, shields[self.seat]))
        self._verify_age_end(age)

    def _on_age_end(self, sender, msg):
        self.age_end_rx[msg["age"]][sender] = msg["shields"]
        self._verify_age_end(msg["age"])

    def _verify_age_end(self, age):
        """Compare what others reported with what the Public Log says."""
        computed = self.shields_by_age.get(age)
        if computed is None:
            return      # their report came early; we check once we have our own numbers
        for seat in self.age_end_rx[age]:
            reported = self.age_end_rx[age][seat]
            if seat == self.seat or seat not in computed:
                continue
            if reported != computed[seat] and (age, seat) not in self.age_flagged:
                self.age_flagged.add((age, seat))
                self.report_problem(seat, AGE_MISMATCH,
                                    "AGE_END age {} says {} shields but the Public Log says {}".format(
                                        age, reported, computed[seat]))

    def age_end_complete(self, age):
        self.tick()
        for seat in self.live():
            if seat not in self.age_end_rx[age]:
                return False
        return True

    # ------------------------------------------------------------------
    # end of the game: scoring
    # ------------------------------------------------------------------
    def begin_game_end(self):
        self._flush(18)
        self._compute_final()
        mine = self.final[self.seat]
        self.score_started = self.clock()
        parts = []
        for field in SCORE_FIELDS + ("total",):
            parts.append("{}={}".format(field, mine[field]))
        self.log("Final score (me): " + ", ".join(parts))
        self._send_score_report()
        self._check_scores()

    def _compute_final(self):
        live = sorted(self.live())
        self.final_live = tuple(live)
        self.final = {}
        for seat in live:
            self.final[seat] = score_seat(seat, self.boards, self.tokens, live)

    def _support(self):
        """Supporting detail sent with every SCORE_REPORT (RFC 7.11)."""
        board = self.boards[self.seat]
        return {"built": list(board.built), "stages": board.stages_built,
                "coins": board.coins, "tokens": list(self.tokens[self.seat])}

    def _send_score_report(self):
        report = make_score_report(self.final[self.seat], self._support())
        self.score_rx[self.seat] = parse_score_report(report)
        self.ctx.broadcast(SCORE_REPORT, report)

    def on_score_mismatch_error(self, offending_seat, detail=""):
        """For Member 4's ERROR handler: when an ERROR SCORE_MISMATCH arrives that names
        us, call this. We send our SCORE_REPORT again, with the supporting detail, so the
        others can check it (RFC 7.11)."""
        if offending_seat != self.seat or self.final is None or self.game_end_sent:
            return
        now = self.clock()
        if now - self._last_resend < 2.0:
            return
        self._last_resend = now
        self.log("We were named in a SCORE_MISMATCH ({}). Sending our SCORE_REPORT again "
                 "with the supporting detail.".format(detail))
        self._send_score_report()

    def _on_score_report(self, sender, msg):
        self.score_rx[sender] = msg
        if sender in self.disputes:
            self.log("Seat {} sent a new SCORE_REPORT; checking it again.".format(sender))
            del self.disputes[sender]
            self.score_flagged.discard(sender)
        self._check_scores()

    def _on_unusable_score_report(self, sender, error):
        """The report cannot be used (for example its total is not the sum of the
        categories). It is NOT counted as agreement: the seat stays disputed until it
        sends a good report or is disconnected."""
        self.score_rx[sender] = None
        self.report_problem(sender, error.code, "SCORE_REPORT: " + error.detail)
        self._start_dispute(sender)
        self._check_scores()

    def _start_dispute(self, seat):
        self.score_flagged.add(seat)
        if seat not in self.disputes:
            self.disputes[seat] = self.clock()
            self.log("Seat {} is disputed. GAME_END is NOT sent until it sends a matching "
                     "SCORE_REPORT or is disconnected (RFC 7.11 / 11.3).".format(seat))
            self.log(self.disclosure(seat))

    def diagnose(self, seat, support):
        """Compare the supporting detail a seat sent with what the Public Log says."""
        if support is None:
            return "it sent no supporting detail"
        board = self.boards[seat]
        problems = []
        only_theirs = list(support["built"])
        only_ours = []
        for card in board.built:
            if card in only_theirs:
                only_theirs.remove(card)
            else:
                only_ours.append(card)
        if only_theirs or only_ours:
            problems.append("built cards differ (only in their list: {}, only in the Public "
                            "Log: {})".format(only_theirs, only_ours))
        if support["stages"] != board.stages_built:
            problems.append("stages {} vs {}".format(support["stages"], board.stages_built))
        if support["coins"] != board.coins:
            problems.append("coins {} vs {}".format(support["coins"], board.coins))
        if sorted(support["tokens"]) != sorted(self.tokens.get(seat, [])):
            problems.append("military tokens {} vs {}".format(support["tokens"],
                                                              self.tokens.get(seat)))
        if not problems:
            return "its supporting detail matches the Public Log, so the scoring itself differs"
        return "; ".join(problems)

    def disclosure(self, seat):
        """What the accused seat's supporting detail shows, next to our Public Log."""
        board = self.boards[seat]
        text = "Disclosure for seat {} ({} {}): Public Log has built {}; stages {}/{}; " \
               "coins {}; tokens {}".format(seat, board.wonder, board.side, board.built,
                                            board.stages_built, len(board.stages), board.coins,
                                            self.tokens.get(seat))
        report = self.score_rx.get(seat)
        if report is not None:
            text += ". Comparing with what it sent: " + self.diagnose(seat, report["support"])
        mine = self.final.get(seat) if self.final else None
        if mine is not None:
            parts = []
            for field in SCORE_FIELDS + ("total",):
                parts.append("{}={}".format(field, mine[field]))
            text += ". Public Log score: " + ", ".join(parts)
        return text

    def _score_again_if_players_changed(self):
        """RFC 11.3: a disconnected seat is left out of scoring comparisons. If the live
        players changed after we scored (Member 4 dropped someone), score again for the
        players who are left and send a fresh SCORE_REPORT. Reports we already hold were
        made for the old ring, so they are checked again against the new scores."""
        live = tuple(sorted(self.live()))
        if live == self.final_live:
            return
        self.log("Live players changed {} -> {}: scoring again without the dropped seat(s)."
                 .format(list(self.final_live), list(live)))
        self._compute_final()
        self.score_flagged.clear()
        self.disputes.clear()
        if self.seat in self.final:
            self._send_score_report()

    def _check_scores(self):
        if self.final is None or self.game_end_sent:
            return      # reports that arrive early wait until we have our own numbers
        self._score_again_if_players_changed()

        # 1. Compare every report with what we computed for that seat
        for seat in sorted(self.score_rx):
            report = self.score_rx[seat]
            if report is None or seat in self.score_flagged or seat not in self.final:
                continue
            mine = self.final[seat]
            differences = {}
            for field in SCORE_FIELDS + ("total",):
                if report[field] != mine[field]:
                    differences[field] = (report[field], mine[field])
            if differences:
                self.report_problem(seat, SCORE_MISMATCH,
                                    "SCORE_REPORT differs from the Public Log (reported, computed): "
                                    "{}. {}".format(differences, self.diagnose(seat, report["support"])))
                self._start_dispute(seat)

        # 2. GAME_END only when enough players remain and EVERY live player has sent a
        #    good, matching SCORE_REPORT (RFC 7.11). A disputed or malformed report never
        #    counts. The only ways out are a matching correction or a disconnection.
        live = self.live()
        if self.seat not in self.score_rx:
            return
        if len(live) < MIN_PLAYERS:
            self.warn_once("too-few", "Fewer than {} players remain, so the session cannot "
                           "close (RFC 11.1).".format(MIN_PLAYERS))
            return
        for seat in live:
            if self.score_rx.get(seat) is None or seat in self.disputes:
                return

        live_scores = {}
        for seat in live:
            live_scores[seat] = self.final[seat]
        self.winner = winner_seat(live_scores)
        rows = []
        for seat in sorted(live_scores):
            rows.append({"seat": seat, "total": live_scores[seat]["total"],
                         "coins": live_scores[seat]["coins"]})
        self.game_end_sent = True
        self.ctx.broadcast(GAME_END, make_game_end(self.winner, rows))
        self.log("GAME_END: winner is seat {}. Scores: {}".format(
            self.winner, [(r["seat"], r["total"], r["coins"]) for r in rows]))
        for sender in list(self.game_end_rx):
            self._verify_game_end(sender)

    def _on_game_end(self, sender, msg):
        self.game_end_rx[sender] = msg
        self._verify_game_end(sender)

    def _verify_game_end(self, sender):
        """A received GAME_END must match our own result: same winner, same seats, and
        the same total AND coins for every seat."""
        if self.final is None or sender in self.game_end_flagged:
            return
        msg = self.game_end_rx[sender]
        mine = {}
        for seat in self.live():
            if seat in self.final:
                mine[seat] = self.final[seat]
        rows = {}
        for row in msg["final_scores"]:
            rows[row["seat"]] = row
        problems = []
        if len(rows) != len(msg["final_scores"]):
            problems.append("a seat is listed twice")
        if set(rows) != set(mine):
            problems.append("seats {} instead of {}".format(sorted(rows), sorted(mine)))
        for seat in sorted(mine):
            if seat not in rows:
                continue
            if rows[seat]["total"] != mine[seat]["total"]:
                problems.append("seat {} total {} vs {}".format(seat, rows[seat]["total"],
                                                                 mine[seat]["total"]))
            if rows[seat]["coins"] != mine[seat]["coins"]:
                problems.append("seat {} coins {} vs {}".format(seat, rows[seat]["coins"],
                                                                 mine[seat]["coins"]))
        if mine and msg["winner_seat"] != winner_seat(mine):
            problems.append("winner {} vs {}".format(msg["winner_seat"], winner_seat(mine)))
        if problems:
            self.game_end_flagged.add(sender)
            self.report_problem(sender, SCORE_MISMATCH,
                                "GAME_END does not match our result: " + "; ".join(problems))

    # ------------------------------------------------------------------
    # timers
    # ------------------------------------------------------------------
    def tick(self):
        """Checks the AGE_END and SCORE_REPORT timeouts. The engine calls this
        through age_end_complete/poll_resolve, and play.py calls it every loop."""
        if self.ctx is None:
            return      # not attached yet (still in the lobby)
        now = self.clock()
        for age in self.age_end_started:
            missing = self.live() - set(self.age_end_rx[age])
            if len(missing) > 0 and now - self.age_end_started[age] >= T_AGE_END_TIMEOUT:
                self.notify_timeout("AGE_END", missing)

        if self.score_started is not None and not self.game_end_sent:
            live = self.live()
            missing = live - set(self.score_rx)
            if len(missing) > 0 and now - self.score_started >= T_SCORE_TIMEOUT:
                self.notify_timeout("SCORE_REPORT", missing)
            unresolved = set()
            for seat in self.disputes:
                if seat in live and now - self.disputes[seat] >= T_SCORE_TIMEOUT:
                    unresolved.add(seat)
            if len(unresolved) > 0:
                self.warn_once(("unresolved", tuple(sorted(unresolved))),
                               "SCORE DISPUTE UNRESOLVED for seat(s) {}: no matching report "
                               "after {}s. Handing it to the liveness procedure (Member 4); "
                               "GAME_END stays blocked until they correct it or are "
                               "disconnected.".format(sorted(unresolved), T_SCORE_TIMEOUT))
                self.notify_timeout("SCORE_REPORT", unresolved)
            self._check_scores()    # a seat dropped by Member 4 may unblock GAME_END