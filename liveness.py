"""Member 4 - Lennard: error handling, liveness and disconnection consensus.

Covers RFC 7WD-1 Sections 6.3, 7.9 (last part), 10 and 11, and the
ERROR (0x14), PING (0x15), PONG (0x16) and DISCONNECT (0x17) messages.

This file only holds the *decisions* (who is live, when to report, when to
drop someone). It never touches a socket. Everything that goes on the wire
goes through a small "net" object that member4_peer.py provides, so the same
class can be unit-tested with a fake network and a fake clock
(see test_liveness.py).

How a seat gets marked DISCONNECTED (RFC 11.3):

  1. Broadcast barriers (CARD_COMMIT, CARD_REVEAL, ACTION_ANNOUNCE, AGE_END).
     Every peer can see these on its own, so no vote is needed. A seat gets a
     "strike" for each T_TURN_TIMEOUT window it is still missing. Two strikes
     in a row -> DISCONNECTED.
  2. One-time barriers (SCORE_REPORT; the seed barriers belong to Member 1).
     A single miss -> DISCONNECTED (RFC 11.3, second paragraph).
  3. Private exchanges (RESOURCE_QUERY with no RESOURCE_OFFER, a missing
     HAND_PASS, or a channel that hit RETRY_MAX). Only one peer sees these,
     so it must NOT drop the seat by itself. It starts an "incident":
        - it broadcasts ERROR {TIMEOUT, offending_peer, incident_id}
        - every other peer PINGs the suspect, retries once, and only if
          there is still no PONG it echoes the same ERROR (same incident_id)
        - the seat is dropped only when EVERY live peer except the suspect
          has reported that same incident_id (RFC 7.9, 11.3).
  4. A peer that says it is leaving (DISCONNECT about itself) is dropped
     straight away.

When a seat is dropped we broadcast DISCONNECT {reason, peer}. The RFC payload
only has "reason"; "peer" is our extension so receivers know who was dropped
(RFC 8.3 says receivers ignore fields they don't know, so this stays
compatible). A DISCONNECT about somebody else is only logged: each peer
still waits for its own evidence, so one peer can never drop another alone.

If fewer than 3 seats are left, the session aborts: DISCONNECT {QUORUM_LOST}.
"""

import secrets
import time

from draft_interfaces import LivenessInterface

# ---------------------------------------------------------------------------
# Message types and enumerations (RFC 8.1 and 8.2)
# ---------------------------------------------------------------------------
ERROR = 0x14
PING = 0x15
PONG = 0x16
DISCONNECT = 0x17

COMMITMENT_MISMATCH = "COMMITMENT_MISMATCH"
RING_MISMATCH = "RING_MISMATCH"
AGE_MISMATCH = "AGE_MISMATCH"
SCORE_MISMATCH = "SCORE_MISMATCH"
MALFORMED_MESSAGE = "MALFORMED_MESSAGE"
OUT_OF_PHASE = "OUT_OF_PHASE"
TIMEOUT = "TIMEOUT"
ERROR_CODES = frozenset([COMMITMENT_MISMATCH, RING_MISMATCH, AGE_MISMATCH,
                         SCORE_MISMATCH, MALFORMED_MESSAGE, OUT_OF_PHASE, TIMEOUT])

USER_QUIT = "USER_QUIT"
QUORUM_LOST = "QUORUM_LOST"
PROTOCOL_VIOLATION = "PROTOCOL_VIOLATION"
DISCONNECT_REASONS = frozenset([USER_QUIT, QUORUM_LOST, PROTOCOL_VIOLATION, TIMEOUT])

# ---------------------------------------------------------------------------
# Timing (RFC Section 10)
# ---------------------------------------------------------------------------
T_TURN_TIMEOUT = 8.0
T_RESOURCE_TIMEOUT = 5.0
MIN_PLAYERS = 3
STRIKES_TO_DROP = 2          # "misses two consecutive T_TURN_TIMEOUT barriers"

# Barrier names, exactly as Member 2's engine and Member 3's rules pass them.
BROADCAST_BARRIERS = ("CARD_COMMIT", "CARD_REVEAL", "HAND_PASS/ACTION_ANNOUNCE")
# These barriers happen only once at their logical point.  Every survivor sees
# the same broadcast absence, so a single timeout is sufficient (RFC 11.3).
ONE_SHOT_BARRIERS = ("AGE_END", "SCORE_REPORT")


# ---------------------------------------------------------------------------
# Small helpers (also used by member4_peer.py and the tests)
# ---------------------------------------------------------------------------
def new_incident_id():
    """64-bit random value, 16 lowercase hex characters (RFC 8.2)."""
    return secrets.token_hex(8)


def is_lower_hex(value, length):
    return (isinstance(value, str) and len(value) == length
            and all(c in "0123456789abcdef" for c in value))


def make_error(code, offending_seat, detail, incident_id=None):
    """Build an ERROR payload (RFC 8.3, 0x14)."""
    if code not in ERROR_CODES:
        raise ValueError("unknown error code " + repr(code))
    payload = {"code": code, "offending_peer": offending_seat, "detail": str(detail)}
    if incident_id is not None:
        payload["incident_id"] = incident_id
    return payload


def parse_error(payload, num_players):
    """Check a received ERROR payload. Returns it, or raises ValueError."""
    if not isinstance(payload, dict):
        raise ValueError("ERROR payload is not an object")
    if payload.get("code") not in ERROR_CODES:
        raise ValueError("unknown error code {!r}".format(payload.get("code")))
    seat = payload.get("offending_peer")
    if not isinstance(seat, int) or isinstance(seat, bool) or not 0 <= seat < max(num_players, 1):
        raise ValueError("bad offending_peer {!r}".format(seat))
    if not isinstance(payload.get("detail"), str):
        raise ValueError("detail must be a string")
    if "incident_id" in payload and not is_lower_hex(payload["incident_id"], 16):
        raise ValueError("incident_id must be 16 lowercase hex characters")
    return payload


def make_disconnect(reason, seat=None):
    """Build a DISCONNECT payload. 'peer' is our extension (see top of file)."""
    if reason not in DISCONNECT_REASONS:
        raise ValueError("unknown disconnect reason " + repr(reason))
    payload = {"reason": reason}
    if seat is not None:
        payload["peer"] = seat
    return payload


def parse_disconnect(payload, num_players):
    if not isinstance(payload, dict) or payload.get("reason") not in DISCONNECT_REASONS:
        raise ValueError("bad DISCONNECT reason {!r}".format(
            payload.get("reason") if isinstance(payload, dict) else payload))
    seat = payload.get("peer")
    if seat is not None and (not isinstance(seat, int) or isinstance(seat, bool)
                             or not 0 <= seat < num_players):
        raise ValueError("bad DISCONNECT peer {!r}".format(seat))
    return payload


class NullNet:
    """What the Liveness class expects from the network side. member4_peer.py
    supplies the real one; the tests supply a fake one. Every method here is
    called on the network thread."""

    def broadcast_error(self, payload):           # reliable broadcast of ERROR
        pass

    def broadcast_disconnect(self, payload):      # best-effort broadcast of DISCONNECT
        pass

    def send_ping(self, seat):                    # unreliable PING to one seat
        pass

    def barrier_missing(self, barrier):
        """Who is missing from this barrier *right now*:
        (seats missing a broadcast message, seats missing a directed message)."""
        return frozenset(), frozenset()

    def on_seat_dropped(self, seat):              # e.g. re-send a lost HAND_PASS
        pass

    def on_abort(self):                           # fewer than 3 seats left
        pass


# ---------------------------------------------------------------------------
# The liveness module itself
# ---------------------------------------------------------------------------
class Liveness(LivenessInterface):
    """Member 4's replacement for Member 2's placeholder LivenessInterface."""

    def __init__(self, num_players, my_seat, net=None, log=print, clock=time.monotonic,
                 turn_timeout=T_TURN_TIMEOUT, resource_timeout=T_RESOURCE_TIMEOUT,
                 names=None):
        super().__init__(num_players, log)
        self.k = num_players
        self.me = my_seat
        self.net = net or NullNet()
        self.log = log
        self.clock = clock
        self.turn_timeout = turn_timeout
        self.resource_timeout = resource_timeout
        self.names = names or {}

        self.live = set(range(num_players))
        self.disconnected = {}        # seat -> (reason, why)
        self.aborted = False
        self.strikes = {}             # seat -> {"barrier", "count", "since"}
        self.pass_waits = {}          # seat -> {"barrier", "since"}  (missing HAND_PASS)
        self.incidents = {}           # incident_id -> incident record
        self.last_pong = {}           # seat -> clock() of the last PONG
        self.dropped_me = set()       # seats that announced *I* am disconnected
        self.errors_sent = []         # (code, seat, detail, incident_id) - for 'errors' cmd
        self.errors_received = []     # (from_seat, payload)

    # -- LivenessInterface (called by Member 2's engine / Member 3's rules) --
    def live_seats(self):
        return frozenset(self.live)

    def on_protocol_violation(self, seat, code, detail):
        """The engine/rules already broadcast the ERROR. RFC 11.2: log it in
        full and keep playing; a violation on its own never drops a seat."""
        self.errors_sent.append((code, seat, detail, None))
        self.log("[LIVENESS] Logged violation by {}: {} ({}). Seat stays live (RFC 11.2)."
                 .format(self._who(seat), code, detail))

    def on_barrier_timeout(self, age, turn, barrier, missing_seats):
        """A barrier went past its timeout. Engine/rules call this once per barrier."""
        now = self.clock()
        if barrier in ONE_SHOT_BARRIERS:
            # RFC 11.3: SCORE_REPORT happens once per session, so one miss is enough.
            for seat in sorted(missing_seats):
                self.mark_disconnected(seat, TIMEOUT, "missed the one-time {} barrier".format(barrier))
            return

        broadcast_missing, directed_missing = self.net.barrier_missing(barrier)
        for seat in sorted(set(missing_seats) & set(broadcast_missing)):
            if seat in self.live and seat != self.me and seat not in self.strikes:
                self.strikes[seat] = {"barrier": barrier, "count": 1, "since": now}
                self.log("[LIVENESS] Strike 1/{} for {}: missed the {} barrier (Age {} Turn {}). "
                         "Dropped if still missing in {:.0f}s.".format(
                             STRIKES_TO_DROP, self._who(seat), barrier, age, turn,
                             self.turn_timeout))
        for seat in sorted(set(missing_seats) & set(directed_missing)):
            if seat in self.live and seat != self.me and seat not in self.pass_waits:
                # Only *we* can see a missing HAND_PASS, so no strike: if it is
                # still missing after one more window we start an incident.
                self.pass_waits[seat] = {"barrier": barrier, "since": now}
                self.log("[LIVENESS] No HAND_PASS from {} yet (Age {} Turn {}). This is a private "
                         "message, so we will ask the others to check before anyone is dropped."
                         .format(self._who(seat), age, turn))

    def on_resource_timeout(self, seat, detail):
        """Member 3 calls this after RESOURCE_QUERY got no RESOURCE_OFFER twice (RFC 7.9)."""
        self.start_incident(seat, "RESOURCE_QUERY unanswered: " + detail)

    # -- other events (called by member4_peer.py) ---------------------------
    def on_channel_failed(self, seat):
        """Our channel to this seat hit RETRY_MAX (RFC 6.3). That alone must not
        drop the seat (RFC 11.3), so ask everyone else to test their channel."""
        self.log("[LIVENESS] *** Channel to {} FAILED after RETRY_MAX retransmissions. "
                 "Not marking it disconnected on our own (RFC 6.3/11.3); asking the others. ***"
                 .format(self._who(seat)))
        self.start_incident(seat, "channel exceeded RETRY_MAX")

    def on_pong(self, seat):
        self.last_pong[seat] = self.clock()

    def on_error_received(self, from_seat, payload):
        """Called for every ERROR that arrives. Must never crash (rubric)."""
        try:
            parse_error(payload, self.k)
        except ValueError as exc:
            self.log("[ERROR RECEIVED] Malformed ERROR from {}: {}".format(self._who(from_seat), exc))
            if from_seat is not None:
                self.report_error(MALFORMED_MESSAGE, from_seat, "bad ERROR payload: {}".format(exc))
            return
        self.errors_received.append((from_seat, payload))
        offender = payload["offending_peer"]
        self.log("[ERROR RECEIVED] {} reports {} about {}: {}{}".format(
            self._who(from_seat), payload["code"], self._who(offender), payload["detail"],
            " (incident {})".format(payload["incident_id"]) if "incident_id" in payload else ""))
        if payload["code"] == TIMEOUT and "incident_id" in payload:
            self._on_incident_report(from_seat, offender, payload["incident_id"])

    def on_disconnect_received(self, from_seat, payload):
        try:
            parse_disconnect(payload, self.k)
        except ValueError as exc:
            self.log("[DISCONNECT] Malformed DISCONNECT from {}: {}".format(self._who(from_seat), exc))
            self.report_error(MALFORMED_MESSAGE, from_seat, "bad DISCONNECT payload: {}".format(exc))
            return
        reason = payload["reason"]
        about = payload.get("peer", from_seat)
        if about == from_seat:
            # The sender says it is leaving. Nothing to verify: drop it now.
            self.mark_disconnected(from_seat, reason, "it announced it is leaving", announce=False)
        elif about == self.me:
            self.dropped_me.add(from_seat)
            self.log("[DISCONNECT] {} has marked ME as disconnected ({})."
                     .format(self._who(from_seat), reason))
            if self.live - {self.me} and self.live - {self.me} <= self.dropped_me:
                self._abort("every other live peer has marked us DISCONNECTED")
        else:
            # Informational only: we wait for our own evidence (no unilateral drops).
            self.log("[DISCONNECT] {} reports {} as disconnected ({}). We decide from our own "
                     "evidence.".format(self._who(from_seat), self._who(about), reason))

    def user_quit(self):
        """We are leaving on purpose (quit / Ctrl+C)."""
        if not self.aborted:
            self.net.broadcast_disconnect(make_disconnect(USER_QUIT, self.me))

    # -- ERROR sending ----------------------------------------------------
    def report_error(self, code, seat, detail, incident_id=None):
        """Broadcast ERROR (RFC 11.2) and keep a local copy for the 'errors' command."""
        payload = make_error(code, seat, detail, incident_id)
        self.errors_sent.append((code, seat, detail, incident_id))
        self.log("[ERROR SENT] {} about {}: {}{}".format(
            code, self._who(seat), detail,
            " (incident {})".format(incident_id) if incident_id else ""))
        self.net.broadcast_error(payload)

    # -- incidents (RFC 7.9 consensus) ----------------------------------
    def start_incident(self, seat, detail):
        if seat == self.me or seat not in self.live or self.aborted:
            return None
        for incident_id, inc in self.incidents.items():
            if inc["offender"] == seat and not inc["closed"] and self.me in inc["votes"]:
                return incident_id      # we already reported this seat; don't spam
        incident_id = new_incident_id()
        self.incidents[incident_id] = {"offender": seat, "votes": {self.me}, "probe": None,
                                       "closed": False}
        self.report_error(TIMEOUT, seat, detail, incident_id)
        self._check_consensus(incident_id)
        return incident_id

    def _on_incident_report(self, from_seat, offender, incident_id):
        inc = self.incidents.setdefault(
            incident_id, {"offender": offender, "votes": set(), "probe": None, "closed": False})
        if inc["closed"] or offender != inc["offender"]:
            return
        if from_seat in self.live and from_seat != offender:
            inc["votes"].add(from_seat)
        if offender == self.me:
            self.log("[LIVENESS] {} thinks WE are unresponsive (incident {}). We keep answering "
                     "PINGs, so the others will not agree.".format(self._who(from_seat), incident_id))
            return
        if offender in self.live and self.me not in inc["votes"] and inc["probe"] is None:
            # Test our own channel to the suspect: PING, retry once (RFC 7.9).
            inc["probe"] = {"attempt": 1, "started": self.clock(),
                            "deadline": self.clock() + self.resource_timeout}
            self.log("[LIVENESS] Checking {} for incident {}: PING 1/2.".format(
                self._who(offender), incident_id))
            self.net.send_ping(offender)
        self._check_consensus(incident_id)

    def _tick_probes(self):
        now = self.clock()
        for incident_id, inc in list(self.incidents.items()):
            probe = inc["probe"]
            if inc["closed"] or probe is None or probe.get("done"):
                continue
            offender = inc["offender"]
            if self.last_pong.get(offender, -1.0) >= probe["started"]:
                probe["done"] = True
                self.log("[LIVENESS] {} answered our PING: our channel is fine, so we do NOT "
                         "corroborate incident {}.".format(self._who(offender), incident_id))
                continue
            if now < probe["deadline"]:
                continue
            if probe["attempt"] == 1:
                probe["attempt"] = 2
                probe["deadline"] = now + self.resource_timeout
                self.log("[LIVENESS] No PONG from {} yet; PING 2/2 for incident {}.".format(
                    self._who(offender), incident_id))
                self.net.send_ping(offender)
                continue
            probe["done"] = True
            inc["votes"].add(self.me)
            self.report_error(TIMEOUT, offender, "corroborated: no PONG after 2 PINGs", incident_id)
            self._check_consensus(incident_id)

    def _check_consensus(self, incident_id):
        inc = self.incidents[incident_id]
        offender = inc["offender"]
        if inc["closed"] or offender not in self.live:
            return
        needed = self.live - {offender}
        if needed <= inc["votes"]:
            inc["closed"] = True
            self.mark_disconnected(offender, TIMEOUT,
                                   "all {} other live peers corroborated incident {}".format(
                                       len(needed), incident_id))
        elif self.me in inc["votes"]:
            waiting = sorted(needed - inc["votes"])
            self.log("[LIVENESS] Incident {} about {}: {}/{} reports, waiting for {}.".format(
                incident_id, self._who(offender), len(inc["votes"] & needed), len(needed),
                ", ".join(self._who(s) for s in waiting)))

    # -- strikes on broadcast barriers ----------------------------------
    def _tick_strikes(self):
        now = self.clock()
        for seat, strike in list(self.strikes.items()):
            if seat not in self.live:
                del self.strikes[seat]
                continue
            broadcast_missing, _ = self.net.barrier_missing(strike["barrier"])
            if seat not in broadcast_missing:
                del self.strikes[seat]
                self.log("[LIVENESS] {} caught up on {}; strikes cleared.".format(
                    self._who(seat), strike["barrier"]))
                continue
            if now - strike["since"] < self.turn_timeout:
                continue
            strike["count"] += 1
            strike["since"] = now
            if strike["count"] >= STRIKES_TO_DROP:
                del self.strikes[seat]
                self.mark_disconnected(seat, TIMEOUT, "missed {} consecutive {} windows".format(
                    STRIKES_TO_DROP, strike["barrier"]))

        for seat, wait in list(self.pass_waits.items()):
            _, directed_missing = self.net.barrier_missing(wait["barrier"])
            if seat not in self.live or seat not in directed_missing:
                del self.pass_waits[seat]
                continue
            if now - wait["since"] >= self.turn_timeout:
                del self.pass_waits[seat]
                self.start_incident(seat, "HAND_PASS not received")

    # -- dropping a seat / aborting ---------------------------------------
    def mark_disconnected(self, seat, reason, why, announce=True):
        if seat == self.me or seat not in self.live or self.aborted:
            return
        # RFC quorum floor: never publish a live set smaller than three.  If
        # removing this seat would cross the floor, abort while preserving the
        # last valid membership instead of letting peers score with two seats.
        if len(self.live - {seat}) < MIN_PLAYERS:
            self._abort("disconnecting {} would leave fewer than {} live seats".format(
                self._who(seat), MIN_PLAYERS))
            return
        self.live.discard(seat)
        self.disconnected[seat] = (reason, why)
        self.strikes.pop(seat, None)
        self.pass_waits.pop(seat, None)
        self.log("\n" + "!" * 64)
        self.log("[DISCONNECTED] {} is now DISCONNECTED ({}): {}".format(self._who(seat), reason, why))
        self.log("[DISCONNECTED] Live seats: {}. Hand passing skips this seat; it is left out of "
                 "military and scoring (RFC 11.3).".format(sorted(self.live)))
        self.log("!" * 64)
        if announce:
            self.net.broadcast_disconnect(make_disconnect(reason, seat))
        self.net.on_seat_dropped(seat)
        # Somebody leaving can complete other incidents (fewer votes needed).
        for incident_id in list(self.incidents):
            self._check_consensus(incident_id)

    def _abort(self, why):
        if self.aborted:
            return
        self.aborted = True
        self.log("\n" + "#" * 64)
        self.log("[ABORTED] Session aborted (RFC 11.1/11.3): {}.".format(why))
        self.log("#" * 64)
        self.net.broadcast_disconnect(make_disconnect(QUORUM_LOST, self.me))
        self.net.on_abort()

    # -- called on every network-loop pass -------------------------------
    def tick(self):
        if self.aborted:
            return
        self._tick_probes()
        self._tick_strikes()

    # -- display helpers ---------------------------------------------------
    def _who(self, seat):
        if seat is None:
            return "unknown peer"
        name = self.names.get(seat)
        return "seat {} ({})".format(seat, name) if name else "seat {}".format(seat)

    def status_lines(self):
        lines = []
        for seat in range(self.k):
            if seat in self.live:
                state = "live"
            else:
                state = "DISCONNECTED ({}: {})".format(*self.disconnected.get(seat, ("?", "?")))
            if seat in self.strikes:
                state += ", strike {}/{} on {}".format(self.strikes[seat]["count"], STRIKES_TO_DROP,
                                                       self.strikes[seat]["barrier"])
            me = " <- me" if seat == self.me else ""
            lines.append("  {}: {}{}".format(self._who(seat), state, me))
        if self.aborted:
            lines.append("  SESSION ABORTED")
        return lines
