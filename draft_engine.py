"""Draft turn engine (RFC 7WD-1 Sections 7.7 and 7.8).
Member 2 - Yessica

Runs the 3 Ages x 6 turns for one peer. Each turn: choose, CARD_COMMIT,
wait for commits, CARD_REVEAL, wait for reveals, resolve (Member 3),
ACTION_ANNOUNCE, HAND_PASS, then wait for our new hand and everyone's announce.

The transport object needs broadcast(), send_to_seat() and report_violation().
draft_peer.py gives it Member 1's UDP channels; the tests use a fake bus.
on_message() and tick() run on the network thread; submit_choice() can be
called from the input thread.
"""

import queue
import secrets
import time
from collections import Counter, defaultdict

from deck import age_card_ids, seat_hand
from draft_interfaces import DraftContext, LivenessInterface
from draft_protocol import (ACTION_ANNOUNCE, ACTIONS, BUILD, CARD_COMMIT, CARD_REVEAL,
                            COMMITMENT_MISMATCH, DISCARD, HAND_PASS, HAND_SIZE,
                            MESSAGE_NAMES, OUT_OF_PHASE, PASS_DIRECTION, TURNS_PER_AGE,
                            WONDER_STAGE, ProtocolError, compute_commitment,
                            make_build_announce, make_card_commit, make_card_reveal,
                            make_discard_announce, make_hand_pass, make_wonder_announce,
                            parse_action_announce, parse_card_commit, parse_card_reveal,
                            parse_hand_pass, pass_source, pass_target, slot_index,
                            verify_commitment)
from rules_protocol import T_RESOURCE_TIMEOUT

T_TURN_TIMEOUT = 8.0  # RFC Section 10

AGE_NAMES = {1: "I", 2: "II", 3: "III"}

# Engine states
NOT_STARTED = "NOT_STARTED"
CHOOSING = "CHOOSING"
COMMIT_WAIT = "COMMIT_BARRIER"
REVEAL_WAIT = "REVEAL_BARRIER"
RESOLVING = "RESOLVING"
FINISH_WAIT = "PASS_AND_ANNOUNCE_BARRIER"
AGE_END_WAIT = "AGE_END"
COMPLETE = "DRAFT_COMPLETE"


class DraftEngine:
    def __init__(self, db, num_players, my_seat, age_decks, rules, transport,
                 liveness=None, wonder_for_seat=None, auto=False, log=print,
                 clock=time.monotonic, turn_timeout=T_TURN_TIMEOUT,
                 nonce_source=secrets.token_bytes):
        if not 0 <= my_seat < num_players:
            raise ValueError("bad seat")
        for age in (1, 2, 3):
            if len(age_decks[age]) != HAND_SIZE * num_players:
                raise ValueError("Age {} deck must hold {} cards".format(age, HAND_SIZE * num_players))
        self.db = db
        self.k = num_players
        self.seat = my_seat
        self.age_decks = {a: list(d) for a, d in age_decks.items()}
        self.deck_counts = {a: Counter(d) for a, d in age_decks.items()}
        self.valid_ids = {a: age_card_ids(db, a) for a in (1, 2, 3)}
        self.rules = rules
        self.transport = transport
        self.log = log
        self.liveness = liveness or LivenessInterface(num_players, log)
        self.wonder_for_seat = wonder_for_seat or {}
        self.auto = auto
        self.clock = clock
        self.turn_timeout = turn_timeout
        self.nonce_source = nonce_source

        self.state = NOT_STARTED
        self.age, self.turn = 1, 1
        self.hand = []
        self.options = []
        self.my_choice = None
        self.set_aside = {}                       # age -> card (never transmitted)
        self.commits = defaultdict(dict)          # (age, turn) -> seat -> hex
        self.reveals = defaultdict(dict)          # (age, turn) -> seat -> parsed
        self.announces = defaultdict(dict)        # (age, turn) -> seat -> parsed
        self.inbound_pass = {}                    # (age, turn) -> cards
        self.barrier_started = None
        self.timeouts_reported = set()
        self.violations = []                      # (seat, code, detail)
        self.history = []                         # own per-turn record
        self.unverifiable_reveals = 0
        self._choices = queue.Queue()

    # helpers
    @property
    def slot(self):
        return (self.age, self.turn)

    def live(self):
        return frozenset(self.liveness.live_seats())

    def _valid(self, age):
        return self.valid_ids[age]

    def _label(self, age=None, turn=None):
        age = age or self.age
        turn = turn or self.turn
        return "Age {} Turn {}".format(AGE_NAMES[age], turn)

    def _set_state(self, state):
        self.state = state
        self.barrier_started = self.clock()
        self.log("[DRAFT] {} -> state {}".format(self._label(), state))

    def _violation(self, seat, code, detail):
        self.violations.append((seat, code, detail))
        self.log("[PROTOCOL VIOLATION] seat {} {}: {}".format(seat, code, detail))
        self.transport.report_violation(seat, code, detail)
        self.liveness.on_protocol_violation(seat, code, detail)

    # lifecycle
    def start(self):
        ctx = DraftContext(
            db=self.db, num_players=self.k, my_seat=self.seat,
            wonder_for_seat=self.wonder_for_seat,
            broadcast=self.transport.broadcast, send_to_seat=self.transport.send_to_seat,
            live_seats=self.live, log=self.log,
            liveness=self.liveness,   # Member 4
            report_violation=self._violation,   # Member 3 reports rule violations here
            clock=self.clock)
        if not getattr(self.rules, "implemented", False):
            self.log("*" * 64)
            self.log("* PLACEHOLDER GAME RULES ACTIVE (Member 3 module not present). *")
            self.log("* Draft protocol is real; gameplay rules are NOT implemented.  *")
            self.log("*" * 64)
        self.rules.attach(ctx)
        self._start_age(1)
        self.tick()

    def _start_age(self, age):
        self.age, self.turn = age, 1
        self.hand = seat_hand(self.age_decks[age], self.seat)   # RFC 7.7, never transmitted
        self.log("[DEAL] Age {}: seat {} takes cards {}..{} of the shuffled deck: {}".format(
            AGE_NAMES[age], self.seat, self.seat * HAND_SIZE, self.seat * HAND_SIZE + 6, self.hand))
        self.log("[DEAL] Age {} passes {} (to seat {}, from seat {})".format(
            AGE_NAMES[age], PASS_DIRECTION[age],
            pass_target(age, self.seat, self.live()), pass_source(age, self.seat, self.live())))
        self._enter_choosing()

    # step 1: choose + COMMIT
    def _enter_choosing(self):
        self._set_state(CHOOSING)
        options = list(self.rules.legal_actions(self.age, self.turn, list(self.hand)))
        self.options = [(c, a) for c, a in options if c in self.hand and a in ACTIONS]
        if len(self.options) != len(options):
            self.log("[DRAFT] Ignored {} invalid option(s) from rules module".format(
                len(options) - len(self.options)))
        if not self.options:
            self.log("[DRAFT ERROR] Rules module offered no legal action; cannot commit.")
            return
        if self.turn == TURNS_PER_AGE:
            self.log("[DRAFT] Turn 6: play ONE of your 2 cards; the other is discarded silently.")
        if not self.auto:
            self.log(self.choice_prompt())

    def choice_prompt(self):
        lines = ["[CHOOSE] {} - your hand:".format(self._label())]
        for i, card in enumerate(self.hand, 1):
            acts = sorted({a for c, a in self.options if c == card})
            lines.append("  {}. {:<20} allowed: {}".format(i, card, ", ".join(acts) or "-"))
        lines.append("Type: <number> <build|wonder|discard>   e.g. '1 discard'")
        return "\n".join(lines)

    @property
    def awaiting_choice(self):
        return self.state == CHOOSING and bool(self.options) and self.my_choice is None

    def submit_choice(self, card_number, action):
        """Thread-safe. card_number is 1-based index into the current hand."""
        self._choices.put((card_number, action))

    def _try_choose(self):
        choice = None
        if self.auto:
            choice = self.options[0] if self.options else None
        else:
            try:
                number, action = self._choices.get_nowait()
            except queue.Empty:
                return
            if (not isinstance(number, int) or not 1 <= number <= len(self.hand)
                    or (self.hand[number - 1], action) not in self.options):
                self.log("[CHOOSE] Not allowed: card {} action {}.".format(number, action))
                self.log(self.choice_prompt())
                return
            choice = (self.hand[number - 1], action)
        if choice is None:
            return
        card_id, action = choice
        nonce = self.nonce_source(32)
        commitment = compute_commitment(card_id, action, nonce)
        self.my_choice = {"card_id": card_id, "action": action, "nonce": nonce,
                          "commitment": commitment}
        if self.turn == TURNS_PER_AGE:
            rest = list(self.hand)
            rest.remove(card_id)
            self.set_aside[self.age] = rest[0]
            self.rules.on_turn6_set_aside(self.age, rest[0])
            self.log("[TURN 6] Second card set aside silently (never transmitted).")
        self.commits[self.slot][self.seat] = commitment
        self.log("[CARD_COMMIT] {} chose {} / {} -> commitment {}".format(
            self._label(), card_id, action, commitment))
        self.transport.broadcast(CARD_COMMIT, make_card_commit(self.age, self.turn, commitment))
        self._set_state(COMMIT_WAIT)

    # step 3: REVEAL
    def _send_reveal(self):
        c = self.my_choice
        payload = make_card_reveal(self.age, self.turn, c["action"], c["nonce"], c["card_id"])
        parsed = parse_card_reveal(payload, self._valid)
        if not verify_commitment(c["commitment"], c["card_id"], c["action"], c["nonce"]):
            raise AssertionError("own commitment does not verify")
        parsed["verified"] = True
        self.reveals[self.slot][self.seat] = parsed
        self._rule_violation(self.seat, self.rules.on_reveal(
            self.seat, self.age, self.turn, c["action"], parsed["card_id"]))
        self.log("[CARD_REVEAL] {} broadcasting {}".format(
            self._label(), "BUILD " + c["card_id"] if c["action"] == BUILD
            else c["action"] + " (card hidden)"))
        self.transport.broadcast(CARD_REVEAL, payload)
        self._set_state(REVEAL_WAIT)

    # step 4/5/6: RESOLVE, ANNOUNCE, HAND_PASS
    def _begin_resolve(self):
        c = self.my_choice
        self.hand.remove(c["card_id"])                        # RFC 7.8 step 4
        if self.turn == TURNS_PER_AGE:
            self.hand.remove(self.set_aside[self.age])
        self.rules.begin_resolve(self.age, self.turn, c["card_id"], c["action"])
        self._set_state(RESOLVING)

    def _announce_and_pass(self, result):
        c = self.my_choice
        committed = c["action"]
        if result.action != committed and not (committed == BUILD and result.action == DISCARD):
            raise ValueError("rules returned {} for committed {}".format(result.action, committed))
        if result.action == BUILD:
            cost = result.cost_paid or {}
            payload = make_build_announce(self.age, self.turn, c["card_id"],
                                          cost.get("coins"), cost.get("resources_bought", []))
        elif result.action == WONDER_STAGE:
            payload = make_wonder_announce(self.age, self.turn, result.stage_index)
        else:
            payload = make_discard_announce(self.age, self.turn)
            if committed == BUILD:
                self.log("[RESOLVE] BUILD could not be completed (RFC 7.9) -> announcing DISCARD")
        parsed = parse_action_announce(payload, self._valid, self.k)
        self.announces[self.slot][self.seat] = parsed
        self._rule_violation(self.seat, self.rules.on_action_announce(self.seat, parsed))
        self.log("[ACTION_ANNOUNCE] {} {}".format(self._label(), payload))
        self.transport.broadcast(ACTION_ANNOUNCE, payload)

        live = self.live()
        target = pass_target(self.age, self.seat, live)
        cards = list(self.hand)                       # [] on turn 6
        self.transport.send_to_seat(target, HAND_PASS, make_hand_pass(self.age, self.turn, cards))
        self.log("[HAND_PASS] {} sent {} card(s) {} to seat {}".format(
            self._label(), len(cards), PASS_DIRECTION[self.age], target))
        self.history.append({"age": self.age, "turn": self.turn, "card_id": c["card_id"],
                             "committed": committed, "announced": result.action,
                             "passed_to": target, "passed_cards": cards})
        self.hand = []
        self._set_state(FINISH_WAIT)

    def _finish_turn(self):
        cards = self.inbound_pass[self.slot]
        self.hand = list(cards)
        self.history[-1]["received_from"] = pass_source(self.age, self.seat, self.live())
        self.log("[DRAFT] {} complete. New hand: {}".format(self._label(), self.hand))
        self.my_choice = None
        if self.turn < TURNS_PER_AGE:
            self.turn += 1
            self._enter_choosing()
        else:
            self.log("[AGE END] Age {} draft finished; handing over to rules module."
                     .format(AGE_NAMES[self.age]))
            self.rules.begin_age_end(self.age)
            self._set_state(AGE_END_WAIT)

    # main tick
    def tick(self):
        for _ in range(16):          # keep going while the state keeps changing
            before = (self.state, self.slot)
            self._tick_once()
            if (self.state, self.slot) == before:
                break

    def _missing(self, table):
        return self.live() - set(table[self.slot])

    def _check_timeout(self, barrier, missing):
        # A neighbour can be resolving RESOURCE_QUERY for two complete 5 s
        # windows.  Do not give that buyer a turn-barrier strike at 8 s.
        timeout = self.turn_timeout
        if barrier == "HAND_PASS/ACTION_ANNOUNCE":
            timeout = max(timeout, 2 * T_RESOURCE_TIMEOUT)
        if self.clock() - self.barrier_started < timeout:
            return
        key = (self.slot, barrier)
        if key in self.timeouts_reported:
            return
        self.timeouts_reported.add(key)
        self.log("[TIMEOUT] {} {} barrier exceeded {:.0f}s; missing seat(s) {}".format(
            self._label(), barrier, timeout, sorted(missing)))
        self.liveness.on_barrier_timeout(self.age, self.turn, barrier, frozenset(missing))

    def _tick_once(self):
        s = self.state
        if s == CHOOSING:
            if self.options:
                self._try_choose()
        elif s == COMMIT_WAIT:
            missing = self._missing(self.commits)
            if not missing:
                self.log("[BARRIER] {} all {} CARD_COMMITs held".format(self._label(), len(self.live())))
                self._send_reveal()
            else:
                self._check_timeout("CARD_COMMIT", missing)
        elif s == REVEAL_WAIT:
            missing = self._missing(self.reveals)
            if not missing:
                self.log("[BARRIER] {} all CARD_REVEALs verified/recorded".format(self._label()))
                self._begin_resolve()
            else:
                self._check_timeout("CARD_REVEAL", missing)
        elif s == RESOLVING:
            result = self.rules.poll_resolve()
            if result is not None:
                self._announce_and_pass(result)
        elif s == FINISH_WAIT:
            missing = self._missing(self.announces)
            have_pass = self.slot in self.inbound_pass
            if not missing and have_pass:
                self._finish_turn()
            else:
                waiting = set(missing)
                if not have_pass:
                    waiting.add(pass_source(self.age, self.seat, self.live()))
                self._check_timeout("HAND_PASS/ACTION_ANNOUNCE", waiting)
        elif s == AGE_END_WAIT:
            if self.rules.age_end_complete(self.age):
                if self.age < 3:
                    self._start_age(self.age + 1)
                else:
                    self.rules.begin_game_end()
                    self._set_state(COMPLETE)
                    self.log(self.summary())

    # incoming messages (Member 1's layer already removes duplicates and keeps order)
    def on_message(self, seat, msg_type, payload):
        name = MESSAGE_NAMES.get(msg_type, hex(msg_type))
        if seat is None or not 0 <= seat < self.k:
            self.log("[DRAFT] Dropped {} from unknown seat {}".format(name, seat))
            return
        if seat == self.seat:
            return
        if seat not in self.live():
            self.log("[DRAFT] Ignored {} from non-live seat {}".format(name, seat))
            return
        try:
            if msg_type == CARD_COMMIT:
                self._on_commit(seat, payload)
            elif msg_type == CARD_REVEAL:
                self._on_reveal(seat, payload)
            elif msg_type == ACTION_ANNOUNCE:
                self._on_announce(seat, payload)
            elif msg_type == HAND_PASS:
                self._on_hand_pass(seat, payload)
            else:
                return
        except ProtocolError as err:
            self._violation(seat, err.code, "{}: {}".format(name, err.detail))
            return
        self.tick()

    def _check_window(self, age, turn, name):
        """Accept the current turn or the next one. Because of the barriers
        nobody can be more than one turn ahead of us."""
        if self.state == COMPLETE:
            raise ProtocolError(OUT_OF_PHASE, "{} after draft completed".format(name))
        cur = slot_index(self.age, self.turn)
        if slot_index(age, turn) not in (cur, cur + 1):
            raise ProtocolError(OUT_OF_PHASE, "{} for Age {} Turn {} while at {}".format(
                name, age, turn, self._label()))

    def _on_commit(self, seat, payload):
        msg = parse_card_commit(payload)
        key = (msg["age"], msg["turn"])
        self._check_window(*key, name="CARD_COMMIT")
        if seat in self.commits[key]:
            raise ProtocolError(COMMITMENT_MISMATCH, "second CARD_COMMIT for {}".format(key))
        self.commits[key][seat] = msg["commitment"]
        self.log("[PROCESSED] CARD_COMMIT seat {} Age {} Turn {} ({}/{})".format(
            seat, AGE_NAMES[key[0]], key[1], len(self.commits[key]), len(self.live())))

    def _on_reveal(self, seat, payload):
        msg = parse_card_reveal(payload, self._valid)
        key = (msg["age"], msg["turn"])
        self._check_window(*key, name="CARD_REVEAL")
        commitment = self.commits[key].get(seat)
        if commitment is None:
            raise ProtocolError(OUT_OF_PHASE, "CARD_REVEAL without CARD_COMMIT for {}".format(key))
        if seat in self.reveals[key]:
            raise ProtocolError(OUT_OF_PHASE, "second CARD_REVEAL for {}".format(key))
        if msg["ignored_card_id"]:
            self.log("[PROCESSED] seat {} sent card_id on a hidden {} reveal; ignored."
                     .format(seat, msg["action"]))
        if msg["action"] == BUILD:
            if not verify_commitment(commitment, msg["card_id"], BUILD, msg["nonce"]):
                raise ProtocolError(COMMITMENT_MISMATCH,
                                    "BUILD {!r} does not open commitment {}".format(
                                        msg["card_id"], commitment))
            msg["verified"] = True
            how = "VERIFIED BUILD {}".format(msg["card_id"])
        else:
            # No card_id for hidden actions (RFC 7.8 step 3), so we can't check the hash.
            msg["verified"] = False
            self.unverifiable_reveals += 1
            how = "{} accepted UNVERIFIED (card hidden by RFC 7.8 step 3)".format(msg["action"])
        self.reveals[key][seat] = msg
        self.log("[PROCESSED] CARD_REVEAL seat {} Age {} Turn {}: {}".format(
            seat, AGE_NAMES[key[0]], key[1], how))
        self._rule_violation(seat, self.rules.on_reveal(
            seat, key[0], key[1], msg["action"], msg["card_id"]))

    def _on_announce(self, seat, payload):
        msg = parse_action_announce(payload, self._valid, self.k)
        key = (msg["age"], msg["turn"])
        self._check_window(*key, name="ACTION_ANNOUNCE")
        reveal = self.reveals[key].get(seat)
        if reveal is None:
            raise ProtocolError(OUT_OF_PHASE, "ACTION_ANNOUNCE before CARD_REVEAL for {}".format(key))
        if seat in self.announces[key]:
            raise ProtocolError(OUT_OF_PHASE, "second ACTION_ANNOUNCE for {}".format(key))
        revealed, announced = reveal["action"], msg["action"]
        if revealed == BUILD and announced == DISCARD:
            note = " (BUILD fell back to DISCARD, RFC 7.9)"
        elif revealed != announced:
            raise ProtocolError(COMMITMENT_MISMATCH, "announced {} but revealed {}".format(
                announced, revealed))
        elif announced == BUILD and msg["card_id"] != reveal["card_id"]:
            raise ProtocolError(COMMITMENT_MISMATCH, "announced BUILD {!r} but revealed {!r}".format(
                msg["card_id"], reveal["card_id"]))
        else:
            note = ""
        self.announces[key][seat] = msg
        self.log("[PROCESSED] ACTION_ANNOUNCE seat {} Age {} Turn {}: {}{}".format(
            seat, AGE_NAMES[key[0]], key[1], payload, note))
        self._rule_violation(seat, self.rules.on_action_announce(seat, msg))

    def _on_hand_pass(self, seat, payload):
        msg = parse_hand_pass(payload, self._valid)
        key = (msg["age"], msg["turn"])
        self._check_window(*key, name="HAND_PASS")
        expected = pass_source(key[0], self.seat, self.live())
        if seat != expected:
            raise ProtocolError(OUT_OF_PHASE, "HAND_PASS from seat {} but Age {} hands come from seat {}"
                                .format(seat, AGE_NAMES[key[0]], expected))
        if key in self.inbound_pass:
            raise ProtocolError(OUT_OF_PHASE, "second HAND_PASS for {}".format(key))
        if seat not in self.announces[key]:
            raise ProtocolError(OUT_OF_PHASE, "HAND_PASS before sender's ACTION_ANNOUNCE")
        over = Counter(msg["cards"]) - self.deck_counts[key[0]]
        if over:
            raise ProtocolError(COMMITMENT_MISMATCH, "cards not in this Age's deck: {}".format(dict(over)))
        self.inbound_pass[key] = msg["cards"]
        self.log("[PROCESSED] HAND_PASS from seat {} Age {} Turn {}: {} card(s)".format(
            seat, AGE_NAMES[key[0]], key[1], len(msg["cards"])))

    def _rule_violation(self, seat, violation):
        if violation:
            code, detail = violation
            self._violation(seat, code, detail)

    # reporting
    def status(self):
        return "[STATUS] {} | state {} | hand {}".format(self._label(), self.state, self.hand)

    def summary(self):
        lines = ["=" * 60, "DRAFT COMPLETE (seat {}, {} players)".format(self.seat, self.k)]
        for h in self.history:
            lines.append("  Age {:<3} T{} {:<13} {:<20} -> seat {}".format(
                AGE_NAMES[h["age"]], h["turn"], h["announced"], h["card_id"], h["passed_to"]))
        lines.append("Hidden reveals accepted without verification: {}".format(self.unverifiable_reveals))
        lines.append("Protocol violations detected: {}".format(len(self.violations)))
        if not getattr(self.rules, "implemented", False):
            lines.append("NOTE: placeholder rules were used -- coins, effects, trading, "
                         "military and scoring were NOT computed (Member 3).")
        lines.append("=" * 60)
        return "\n".join(lines)
