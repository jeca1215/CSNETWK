"""Hooks between the draft engine and Members 3 and 4.
Member 2 - Yessica

GameRulesInterface: Member 3 subclasses this (rules, trading, scoring).
LivenessInterface: Member 4 subclasses this (disconnects). Default = all live.
PendingMember3Rules: temporary stand-in until Member 3's code is ready. It only
allows DISCARD and doesn't track coins or check anything.
"""

from dataclasses import dataclass, field
from typing import Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

from draft_protocol import BUILD, DISCARD, WONDER_STAGE


@dataclass
class DraftContext:
    """Handed to the rules module once the draft starts (after RING_CONFIRM)."""
    db: dict
    num_players: int
    my_seat: int
    wonder_for_seat: Dict[int, Tuple[str, str]]   # seat -> (board name, "A"/"B")
    broadcast: Callable[[int, dict], None]          # reliable broadcast (Member 1 ARQ)
    send_to_seat: Callable[[int, int, dict], None]  # reliable directed send
    live_seats: Callable[[], FrozenSet[int]]
    log: Callable[[str], None]
    liveness: object = None    # Member 4: lets Member 3's rules report timeouts to liveness.py
    report_violation: object = None   # Member 2 - Yessica: (seat, code, detail) -> ERROR broadcast + Member 4
    clock: object = None   # Member 2 - Yessica: same clock as the engine, for Member 3's timers


@dataclass
class ResolveResult:
    """Result of resolving our own card (RFC 7.8 step 4). The only allowed
    change of action is BUILD -> DISCARD when trading fails (RFC 7.9)."""
    action: str
    cost_paid: Optional[dict] = None   # BUILD: {"coins": int, "resources_bought": [...]}
    stage_index: Optional[int] = None  # WONDER_STAGE


# A violation reported by a rules hook: (RFC 8.2 error_code, detail text).
Violation = Tuple[str, str]


class GameRulesInterface:
    """Member 3 implements these. They're called on the network thread so they
    shouldn't block; trading uses begin_resolve/poll_resolve instead."""

    implemented = True

    # setup / message routing
    def attach(self, ctx: DraftContext) -> None:
        """Called once before Age I is dealt (starting coins, boards, etc.)."""
        raise NotImplementedError

    def message_types(self) -> FrozenSet[int]:
        """Extra reliable message types Member 3 wants routed to on_message
        (e.g. 0x0E RESOURCE_QUERY .. 0x11 AGE_END, 0x12, 0x13)."""
        raise NotImplementedError

    def on_message(self, sender_seat: int, msg_type: int, payload: dict) -> None:
        raise NotImplementedError

    # before card_commit
    def legal_actions(self, age: int, turn: int, hand: Sequence[str]) -> List[Tuple[str, str]]:
        """(card_id, action) pairs this peer may commit. RFC 7.9: affordability
        MUST be decided here, before the binding commit."""
        raise NotImplementedError

    def on_turn6_set_aside(self, age: int, card_id: str) -> None:
        """Local notification of the silently discarded 2nd card on turn 6.
        Nothing about it may be transmitted (RFC 7.8 step 6)."""
        raise NotImplementedError

    # reveal
    def on_reveal(self, seat: int, age: int, turn: int, action: str,
                  card_id: Optional[str]) -> Optional[Violation]:
        """Every verified CARD_REVEAL (incl. own). card_id is None for hidden
        actions. Return a Violation e.g. for an unaffordable BUILD (RFC 7.9)."""
        raise NotImplementedError

    # resolve (private)
    def begin_resolve(self, age: int, turn: int, card_id: str, action: str) -> None:
        """Start RESOLVE for this peer's own committed card (trading etc.)."""
        raise NotImplementedError

    def poll_resolve(self) -> Optional[ResolveResult]:
        """None while still resolving; ResolveResult when ready to ANNOUNCE."""
        raise NotImplementedError

    # announce (public log)
    def on_action_announce(self, seat: int, announce: dict) -> Optional[Violation]:
        """Every structurally-valid ACTION_ANNOUNCE (incl. own), already checked
        for consistency with the seat's CARD_REVEAL. Member 3 appends it to the
        Public Log, updates coins, and performs the RFC 7.8 step 5 chain_from
        check for zero-cost BUILDs."""
        raise NotImplementedError

    # end of age / game
    def begin_age_end(self, age: int) -> None:
        """Called after turn 6's HAND_PASS exchange: military + AGE_END (7.10)."""
        raise NotImplementedError

    def age_end_complete(self, age: int) -> bool:
        """True once the AGE_END barrier is satisfied; next Age deals after."""
        raise NotImplementedError

    def begin_game_end(self) -> None:
        """Called after Age III's AGE_END: scoring/SCORE_REPORT/GAME_END (7.11)."""
        raise NotImplementedError


class LivenessInterface:
    """Member 4 replaces this (RFC 11.3). For now every seat stays live and
    timeouts/violations are only logged."""

    def __init__(self, num_players: int, log: Callable[[str], None] = print):
        self._seats = frozenset(range(num_players))
        self._log = log

    def live_seats(self) -> FrozenSet[int]:
        return self._seats

    def on_barrier_timeout(self, age: int, turn: int, barrier: str,
                           missing_seats: FrozenSet[int]) -> None:
        """Called when a barrier goes past T_TURN_TIMEOUT."""
        self._log("[MEMBER 4 PENDING] {} barrier timed out (Age {} Turn {}), waiting on "
                  "seat(s) {}. No disconnection consensus implemented; still waiting."
                  .format(barrier, age, turn, sorted(missing_seats)))

    def on_protocol_violation(self, seat: int, code: str, detail: str) -> None:
        self._log("[MEMBER 4 PENDING] Violation by seat {} ({}) logged; no "
                  "drop/abort policy implemented.".format(seat, code))


class PendingMember3Rules(GameRulesInterface):
    """Temporary stand-in so the draft can run before Member 3's code exists.
    Not real gameplay: only DISCARD is allowed, no coins, no checks, no scoring."""

    implemented = False
    TAG = "[MEMBER 3 PENDING]"

    def __init__(self):
        self.ctx = None
        self._result = None
        self._warned = set()

    def _warn_once(self, key, text):
        if key not in self._warned:
            self._warned.add(key)
            self.ctx.log("{} {}".format(self.TAG, text))

    def attach(self, ctx):
        self.ctx = ctx
        ctx.log("{} Placeholder rules active: only DISCARD is offered; coins, "
                "trading, effects, Wonder stages, military and scoring are NOT "
                "implemented. This run is NOT complete gameplay.".format(self.TAG))

    def message_types(self):
        return frozenset()

    def on_message(self, sender_seat, msg_type, payload):
        pass

    def legal_actions(self, age, turn, hand):
        self._warn_once(("legal", age, turn),
                        "Age {} Turn {}: BUILD/WONDER_STAGE unavailable until "
                        "affordability check exists.".format(age, turn))
        return [(card, DISCARD) for card in hand]

    def on_turn6_set_aside(self, age, card_id):
        pass

    def on_reveal(self, seat, age, turn, action, card_id):
        self._warn_once(("reveal", age, turn),
                        "Age {} Turn {}: reveals not checked for affordability (RFC 7.9)."
                        .format(age, turn))
        return None

    def begin_resolve(self, age, turn, card_id, action):
        if action != DISCARD:
            raise NotImplementedError("{} requires Member 3's resolve logic".format(action))
        self._warn_once(("discard-coins", age, turn),
                        "Age {} Turn {}: DISCARD would grant +3 coins; coin balance "
                        "not tracked.".format(age, turn))
        self._result = ResolveResult(DISCARD)

    def poll_resolve(self):
        result, self._result = self._result, None
        return result

    def on_action_announce(self, seat, announce):
        self._warn_once(("announce", announce["age"], announce["turn"]),
                        "Age {} Turn {}: announces not added to a Public Log; "
                        "chain_from check not performed.".format(announce["age"], announce["turn"]))
        return None

    def begin_age_end(self, age):
        self.ctx.log("{} Age {} ended: military resolution and AGE_END (0x11) NOT "
                     "performed.".format(self.TAG, age))

    def age_end_complete(self, age):
        return True

    def begin_game_end(self):
        self.ctx.log("{} Game end: scoring, SCORE_REPORT and GAME_END NOT performed."
                     .format(self.TAG))
