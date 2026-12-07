"""Member 4 - Lennard: the full 7WD peer with error handling, liveness and chat.

    python member4_peer.py --name Alice --room cs-netwk-w3 [--auto] [--verbose]

It builds on top of everyone else's work without copying it:

    LobbyPeer (Member 1) -> HelloLobbyPeer -> SeedLobbyPeer -> DealLobbyPeer
      -> DraftPeer (Member 2) -> Member3Peer (Member 3, play.py)
        -> Member4Peer (this file)

What this file adds:
  * PING / PONG (0x15/0x16): unreliable, never ACKed or retransmitted (RFC 8.1).
    Every channel is PINGed every few seconds; the round-trip time seeds that
    channel's retransmission timeout (RTO) the way TCP does (RFC 10).
  * ERROR (0x14): undecodable packets -> MALFORMED_MESSAGE; every ERROR we
    receive is checked and handed to liveness.py, never crashes the peer.
  * DISCONNECT (0x17): best-effort (sent once, unreliable). Who gets dropped
    and when is decided in liveness.py.
  * DIRECT_MESSAGE / GROUP_MESSAGE (0x18/0x19): chat, see chat.py.
  * Testing tools: --loss (random packet loss) and --faults (commands that make
    this peer misbehave on purpose so we can show every error path).

Threads: Member 1's game_loop thread does all network work. The keyboard
thread never touches a channel directly; it puts work in self.outbox, which
the network thread runs on its next pass (check_handshake_ready, ~every 50 ms).
"""

import argparse
import queue
import random
import struct
import threading
import time

from chat import (CHAT_TYPES, DIRECT_MESSAGE, GROUP_MESSAGE, check_text, format_chat,
                  make_chat, parse_chat, parse_chat_command)
from draft_engine import AGE_END_WAIT, COMMIT_WAIT, COMPLETE, FINISH_WAIT, REVEAL_WAIT
from draft_peer import say
from draft_protocol import CARD_COMMIT, CARD_REVEAL, HAND_PASS, make_hand_pass, pass_source, pass_target
from liveness import (DISCONNECT, ERROR, MALFORMED_MESSAGE, PING, PONG, T_TURN_TIMEOUT,
                      Liveness, make_disconnect, USER_QUIT)
from lobby_hello import FLAG_ACK, RTO_INIT, RTO_MAX
from lobby_seed import RING_CONFIRM, SEED_REVEAL
from member3_rules import Member3Rules
from packet import HEADER_FORMAT, HEADER_SIZE, PROTOCOL_VERSION
from play import Member3Peer
from rules_protocol import AGE_END, RESOURCE_QUERY, SCORE_REPORT

PING_INTERVAL = 5.0          # seconds between RTT PINGs on each channel
HAND_PASS_RESEND_DELAY = 3.0 # give the other peers time to drop the same seat first

MESSAGE_NAMES = {
    0x05: "HELLO", 0x06: "HELLO_ACK", 0x07: "SEED_COMMIT", 0x08: "SEED_REVEAL",
    0x09: "RING_CONFIRM", 0x0A: "CARD_COMMIT", 0x0B: "CARD_REVEAL", 0x0C: "ACTION_ANNOUNCE",
    0x0D: "HAND_PASS", 0x0E: "RESOURCE_QUERY", 0x0F: "RESOURCE_OFFER", 0x10: "RESOURCE_BUY",
    0x11: "AGE_END", 0x12: "SCORE_REPORT", 0x13: "GAME_END", 0x14: "ERROR", 0x15: "PING",
    0x16: "PONG", 0x17: "DISCONNECT", 0x18: "DIRECT_MESSAGE", 0x19: "GROUP_MESSAGE",
}

# --cheat / 'cheat <kind>': which outgoing broadcast gets tampered with (testing only).
CHEAT_TYPES = {"seed": SEED_REVEAL, "ring": RING_CONFIRM, "reveal": CARD_REVEAL,
               "age": AGE_END, "score": SCORE_REPORT}

HELP = """Member 4 commands:
  gm <text>              chat to everyone (GROUP_MESSAGE)
  dm <seat|name> <text>  chat to one player (DIRECT_MESSAGE)
  who                    seats, names and who is live / disconnected
  rtt                    measured round-trip time and RTO per channel
  errors                 ERRORs we sent and received
  verbose [on|off]       turn packet logging on/off while running
  quit                   leave (sends DISCONNECT USER_QUIT)"""

FAULT_HELP = """Fault-injection commands (--faults):
  silent                 stop sending and receiving everything (looks like a crash)
  mute-trade             ignore RESOURCE_QUERYs (toggle) -> resource-timeout incident
  badpacket <seat>       send an undecodable packet -> MALFORMED_MESSAGE
  phase <seat>           send a CARD_REVEAL for the wrong turn -> OUT_OF_PHASE
  cheat <seed|ring|reveal|age|score>  tamper with our next such broadcast"""


class Member4Peer(Member3Peer):
    def __init__(self, name, room, verbose, both_sides=False, auto=False, rules=None,
                 loss=0.0, faults=False, cheats=(), ping_interval=PING_INTERVAL,
                 turn_timeout=T_TURN_TIMEOUT):
        super().__init__(name, room, verbose, both_sides, auto, rules)
        self.loss = loss
        self.faults = faults
        self.cheats = set(cheats)
        self.ping_interval = ping_interval
        self.turn_timeout = turn_timeout    # RFC 10: SHOULD be configurable; all peers must match
        self.liveness = None
        self.aborted = False
        self.silent = False
        self.mute_trade = False
        self.quit_sent = False
        self.quit_requested = False
        self.outbox = queue.Queue()     # work from the keyboard thread for the network thread
        self.rtt = {}                   # peer_id -> {"srtt", "rttvar", "last_ms", "samples"}
        self.last_ping_round = 0.0
        self.pending_resends = []       # (due_time, dropped_seat)
        for msg_type in CHAT_TYPES:
            self.register_handler(msg_type,
                                  lambda peer_id, payload, t=msg_type: self._on_chat(t, peer_id, payload))

    # ------------------------------------------------------------------
    # seat <-> peer id helpers
    # ------------------------------------------------------------------
    def seat_of_peer(self, peer_id):
        return self.seat_of.get(peer_id) if self.seat_of else None

    def peer_of_seat(self, seat):
        return self.ring[seat] if self.ring is not None and 0 <= seat < len(self.ring) else None

    def label(self, peer_id):
        name = self.name if peer_id == self.my_id else self.channels.get(peer_id, {}).get("name", "?")
        seat = self.seat_of_peer(peer_id)
        return "{} (seat {})".format(name, seat) if seat is not None else "{} (peer {})".format(name, peer_id)

    def is_live_peer(self, peer_id):
        seat = self.seat_of_peer(peer_id)
        return self.liveness is None or seat is None or seat in self.liveness.live

    # ------------------------------------------------------------------
    # plug liveness.py into Member 2's engine
    # ------------------------------------------------------------------
    def make_liveness(self, k, seat):
        names = {}
        for s, peer_id in enumerate(self.ring):
            names[s] = self.name if peer_id == self.my_id else self.channels[peer_id]["name"]
        self.liveness = Liveness(k, seat, net=self, log=say, names=names,
                                 turn_timeout=self.turn_timeout)
        say("[MEMBER 4] Liveness active: ERROR/PING/PONG/DISCONNECT handling and chat. "
            "Type 'help' for commands.")
        if not self.auto:
            say("[MEMBER 4] Turn timer: {:.0f}s per barrier. A player still missing after 2 timers "
                "({:.0f}s) is dropped, so choose your card in time!".format(
                    self.turn_timeout, 2 * self.turn_timeout))
        return self.liveness

    def print_final_setup(self):
        super().print_final_setup()                     # creates and starts Member 2's engine
        self.engine.turn_timeout = self.turn_timeout    # same timer for the engine's barriers

    # ------------------------------------------------------------------
    # the "net" object liveness.py talks to (see liveness.NullNet)
    # ------------------------------------------------------------------
    def broadcast_error(self, payload):
        self.broadcast_reliable(ERROR, payload)

    def broadcast_disconnect(self, payload):
        """Best-effort (RFC 8.1): one unreliable copy per channel, no ACK, no retry."""
        for peer_id in sorted(self.channels):
            try:
                self.transmit(peer_id, DISCONNECT, payload, 0)
            except OSError:
                pass

    def send_ping(self, seat):
        peer_id = self.peer_of_seat(seat)
        if peer_id is not None:
            self._send_ping(peer_id)

    def barrier_missing(self, barrier):
        """Who the engine/rules are waiting for right now, split into
        (broadcast messages missing, directed HAND_PASS missing)."""
        e = self.engine
        if e is None:
            return frozenset(), frozenset()
        if barrier == "CARD_COMMIT" and e.state == COMMIT_WAIT:
            return frozenset(e._missing(e.commits)), frozenset()
        if barrier == "CARD_REVEAL" and e.state == REVEAL_WAIT:
            return frozenset(e._missing(e.reveals)), frozenset()
        if barrier == "HAND_PASS/ACTION_ANNOUNCE" and e.state == FINISH_WAIT:
            directed = set()
            if e.slot not in e.inbound_pass:
                directed.add(pass_source(e.age, e.seat, e.live()))
            return frozenset(e._missing(e.announces)), frozenset(directed)
        if barrier == "AGE_END" and e.state == AGE_END_WAIT:
            received = getattr(self.rules, "age_end_rx", {}).get(e.age, {})
            return frozenset(self.liveness.live - set(received)), frozenset()
        return frozenset(), frozenset()

    def on_seat_dropped(self, seat):
    # Stop waiting for messages sent to the disconnected player.
        peer_id = self.peer_of_seat(seat)

        if peer_id is not None:
            channel = self.channels.get(peer_id)

            if channel is not None:
                channel["pending"] = None
                channel["queue"].clear()

                self.log(
                    "[CHANNEL CLEANUP] Cleared pending messages for {}".format(
                        self.label(peer_id)
                    )
                )

    # Preserve Member 4's hand-pass recovery mechanism.
        self.pending_resends.append(
            (time.monotonic() + HAND_PASS_RESEND_DELAY, seat)
        )

    def on_abort(self):
        self.aborted = True
        if not self.auto:
            say("Type 'quit' to exit.")

    # ------------------------------------------------------------------
    # sending
    # ------------------------------------------------------------------
    def transmit(self, peer_id, message_type, payload, seq, flags=0, ack=0):
        if self.silent:
            return
        if self.loss and random.random() < self.loss:
            self.log("[LOSS TEST] Dropped outgoing {} to {} seq={} flags=0x{:02x}".format(
                MESSAGE_NAMES.get(message_type, hex(message_type)), self.label(peer_id), seq, flags))
            return
        super().transmit(peer_id, message_type, payload, seq, flags, ack)

    def broadcast_reliable(self, message_type, payload):
        """Respect Member 1's exclusions before seats, Member 4's seats after."""
        payload = self._maybe_cheat(message_type, dict(payload))
        for peer_id in sorted(self.channels):
            ch = self.channels[peer_id]
            if peer_id in self.disconnected_peers or ch["failed"]:
                continue
            if not self.is_live_peer(peer_id):
                continue
            ch["queue"].append((message_type, dict(payload)))
            self.send_next(peer_id)

    def send_reliable_to(self, peer_id, message_type, payload):
        channel = self.channels.get(peer_id)

        if (
            channel is None
            or channel["failed"]
            or peer_id in self.disconnected_peers
            or not self.is_live_peer(peer_id)
        ):
            self.log(
                "[SEND SKIPPED] Cannot send {} to disconnected or unavailable peer {}.".format(
                    MESSAGE_NAMES.get(message_type, hex(message_type)),
                    peer_id
                )
            )
            return

        channel["queue"].append((message_type, dict(payload)))
        self.send_next(peer_id)

    def send_next(self, peer_id):
        """Same as Member 1's, but a new message uses this channel's measured RTO."""
        channel = self.channels[peer_id]
        before = channel["pending"]
        super().send_next(peer_id)
        pending = channel["pending"]
        if pending is not None and pending is not before and "rto_est" in channel:
            pending["rto"] = channel["rto_est"]
            pending["deadline"] = time.monotonic() + pending["rto"]

    def _send_ping(self, peer_id):
        self.transmit(peer_id, PING, {"sent_at_ms": int(time.monotonic() * 1000)}, 0)

    def retry_timed_out(self):
        """Member 1's retransmission, plus: tell liveness when a channel dies."""
        before = {pid for pid, ch in self.channels.items() if ch["failed"]}
        super().retry_timed_out()
        for peer_id, channel in self.channels.items():
            if channel["failed"] and peer_id not in before and self.liveness is not None:
                seat = self.seat_of_peer(peer_id)
                if seat is not None:
                    self.liveness.on_channel_failed(seat)

    # ------------------------------------------------------------------
    # receiving
    # ------------------------------------------------------------------
    def handle_message(self, message, source_address):
        if self.silent:
            return
        peer_id = message["sender_id"]
        channel = self.channels.get(peer_id)
        msg_type = message["message_type"]
        is_bare_ack = message["flags"] & FLAG_ACK and message["sequence_number"] == 0
        if (channel is not None and message["session_id"] == self.lobby_id.hex()
                and source_address == channel["address"]
                and msg_type in (PING, PONG, DISCONNECT) and not is_bare_ack):
            self._on_unreliable(peer_id, msg_type, message["payload"])
            return
        before = channel["expected_seq"] if channel is not None else None
        super().handle_message(message, source_address)
        delivered = channel is not None and channel["expected_seq"] == before + 1
        if delivered and msg_type == ERROR and self.liveness is not None:
            payload = message["payload"]
            self.liveness.on_error_received(self.seat_of_peer(peer_id), payload)
            # RFC 11.2 / Member 3 repair hook.  Never let a malformed ERROR
            # escape this receive path: Liveness already logs/reports it.
            if (isinstance(payload, dict) and payload.get("code") == "SCORE_MISMATCH"
                    and payload.get("offending_peer") == getattr(self.rules, "seat", None)):
                hook = getattr(self.rules, "on_score_mismatch_error", None)
                if hook is not None:
                    try:
                        hook(payload["offending_peer"], payload.get("detail", ""))
                    except Exception as exc:
                        say("[ERROR RECEIVED] SCORE_MISMATCH repair was ignored: {}".format(exc))

    def _on_unreliable(self, peer_id, msg_type, payload):
        self.log("[RECEIVED] from {} type=0x{:02x} {} (unreliable: no ACK) payload={}".format(
            self.label(peer_id), msg_type, MESSAGE_NAMES[msg_type], payload))
        seat = self.seat_of_peer(peer_id)
        try:
            if msg_type == PING:
                sent = payload.get("sent_at_ms")
                if not isinstance(sent, int) or isinstance(sent, bool):
                    raise ValueError("PING needs an integer sent_at_ms")
                self.transmit(peer_id, PONG, {"echo_sent_at_ms": sent}, 0)   # answer at once
            elif msg_type == PONG:
                echo = payload.get("echo_sent_at_ms")
                if not isinstance(echo, int) or isinstance(echo, bool):
                    raise ValueError("PONG needs an integer echo_sent_at_ms")
                self._update_rtt(peer_id, int(time.monotonic() * 1000) - echo)
                if self.liveness is not None and seat is not None:
                    self.liveness.on_pong(seat)
            elif msg_type == DISCONNECT:
                if getattr(self.rules, "game_over", False) or self.quit_sent:
                    say("[DISCONNECT] {} left ({}); the game is already over.".format(
                        self.label(peer_id), payload.get("reason")))
                elif self.liveness is not None and seat is not None:
                    self.liveness.on_disconnect_received(seat, payload)
                else:
                    self.on_pregame_disconnect(peer_id, payload)
        except (ValueError, AttributeError) as exc:
            self._malformed(peer_id, "{}: {}".format(MESSAGE_NAMES[msg_type], exc))

    def _update_rtt(self, peer_id, rtt_ms):
        """RFC 10: seed RTO from measured RTT (same formula as TCP, RFC 6298)."""
        if rtt_ms < 0 or rtt_ms > 60000:
            return
        r = rtt_ms / 1000.0
        est = self.rtt.setdefault(peer_id, {"samples": 0})
        if est["samples"] == 0:
            est["srtt"], est["rttvar"] = r, r / 2
        else:
            est["rttvar"] = 0.75 * est["rttvar"] + 0.25 * abs(est["srtt"] - r)
            est["srtt"] = 0.875 * est["srtt"] + 0.125 * r
        est["samples"] += 1
        est["last_ms"] = rtt_ms
        rto = min(RTO_MAX, max(RTO_INIT, est["srtt"] + 4 * est["rttvar"]))
        self.channels[peer_id]["rto_est"] = rto
        self.log("[RTT] {} rtt={}ms srtt={:.1f}ms -> RTO {:.0f}ms".format(
            self.label(peer_id), rtt_ms, est["srtt"] * 1000, rto * 1000))

    def on_invalid_packet(self, data, address, exc):
        """Member 1's game_loop could not decode a packet (hook in lobby_hello.py)."""
        print("[INVALID GAME PACKET] from {}: {}".format(address, exc), flush=True)
        if len(data) < HEADER_SIZE:
            return                                   # can't even tell who sent it
        try:
            fields = struct.unpack(HEADER_FORMAT, data[:HEADER_SIZE])
        except struct.error:
            return
        version, sender = fields[0], fields[5]
        channel = self.channels.get(sender)
        if version == PROTOCOL_VERSION and channel is not None and channel["address"] == address:
            self._malformed(sender, "undecodable packet: {}".format(exc))

    def _malformed(self, peer_id, detail):
        seat = self.seat_of_peer(peer_id)
        if self.liveness is not None and seat is not None:
            self.liveness.report_error(MALFORMED_MESSAGE, seat, detail)
        else:
            say("[MALFORMED] from {} (no seat yet, logged only): {}".format(self.label(peer_id), detail))

    def dispatch(self, peer_id, msg_type, payload):
        if self.mute_trade and msg_type == RESOURCE_QUERY:
            say("[FAULT] mute-trade: ignoring RESOURCE_QUERY from {}".format(self.label(peer_id)))
            return
        super().dispatch(peer_id, msg_type, payload)

    # ------------------------------------------------------------------
    # chat (RFC 7.12) - never passed to the engine or the rules
    # ------------------------------------------------------------------
    def _on_chat(self, msg_type, peer_id, payload):
        try:
            text = parse_chat(payload)
        except ValueError as exc:
            self._malformed(peer_id, "{}: {}".format(MESSAGE_NAMES[msg_type], exc))
            return
        if not self.is_live_peer(peer_id):
            self.log("[CHAT] Ignored chat from disconnected {}".format(self.label(peer_id)))
            return
        say(format_chat(msg_type, self.label(peer_id), text))

    def _chat_command(self, kind, target, text):
        if not self.handshake_ready:
            say("Chat is only available after every HELLO channel is up (RFC 7.12).")
            return
        try:
            payload = make_chat(text)
        except ValueError as exc:
            say("Not sent: {}".format(exc))
            return
        if kind == "gm":
            self.outbox.put(lambda: self.broadcast_reliable(GROUP_MESSAGE, payload))
            say("[CHAT][ALL] {} (you): {}".format(self.name, text))
            return
        peer_id = self._find_peer(target)
        if peer_id is None:
            return
        self.outbox.put(lambda: self.send_reliable_to(peer_id, DIRECT_MESSAGE, payload))
        say("[CHAT][DM to {}] {}".format(self.label(peer_id), text))

    def _find_peer(self, target):
        """'dm 2 hi' (seat number) or 'dm Bob hi' (name)."""
        if not target:
            say("Usage: dm <seat|name> <text>")
            return None
        peer_id = None
        if target.isdigit():
            if self.ring is None:
                say("Seats are not assigned yet; use the player's name instead.")
                return None
            peer_id = self.peer_of_seat(int(target))
        else:
            for pid, channel in self.channels.items():
                if channel["name"].lower() == target.lower():
                    peer_id = pid
        if peer_id is None or peer_id == self.my_id:
            say("No other player called {!r}. Type 'who' to see the seats.".format(target))
            return None
        if not self.is_live_peer(peer_id):
            say("{} is disconnected.".format(self.label(peer_id)))
            return None
        return peer_id

    # ------------------------------------------------------------------
    # main network-thread hook (Member 1's game_loop calls this ~every 50 ms)
    # ------------------------------------------------------------------
    def check_handshake_ready(self):
        while True:
            try:
                job = self.outbox.get_nowait()
            except queue.Empty:
                break
            try:
                job()
            except (OSError, KeyError, ValueError) as exc:
                say("[MEMBER 4] Could not run command: {}".format(exc))
        if self.aborted:
            return                       # game is over; stop the engine and rules
        super().check_handshake_ready()  # Members 1, 2, 3
        if not self.handshake_ready:
            return
        now = time.monotonic()
        if now - self.last_ping_round >= self.ping_interval:
            self.last_ping_round = now
            for peer_id in sorted(self.channels):
                if self.is_live_peer(peer_id):
                    self._send_ping(peer_id)
        self._run_due_resends(now)
        if self.liveness is not None:
            self.liveness.tick()

    def _run_due_resends(self, now):
        """A dropped seat may have swallowed the hand we passed it. Send that hand
        to our new neighbour instead (RFC 11.3: the dropped seat is skipped)."""
        due = [item for item in self.pending_resends if item[0] <= now]
        self.pending_resends = [item for item in self.pending_resends if item[0] > now]
        e = self.engine
        for _, dropped in due:
            if e is None or not e.history:
                continue
            # Our latest HAND_PASS went to the seat that just died, so the next
            # live seat is waiting for it. (We may already be past that turn:
            # we only needed the dropped seat's ANNOUNCE, not its hand.)
            last = e.history[-1]
            if last.get("passed_to") != dropped:
                continue
            target = pass_target(last["age"], e.seat, e.live())
            if target in (dropped, e.seat):
                continue
            if target in getattr(self.rules, "age_end_rx", {}).get(last["age"], {}):
                continue        # its AGE_END proves it already finished that Age's turns
            say("[LIVENESS] Re-sending our Age {} Turn {} hand to seat {} because seat {} was "
                "dropped (RFC 11.3: its neighbours become adjacent).".format(
                    last["age"], last["turn"], target, dropped))
            e.transport.send_to_seat(target, HAND_PASS,
                                     make_hand_pass(last["age"], last["turn"], last["passed_cards"]))
            last["passed_to"] = target

    # ------------------------------------------------------------------
    # testing tools
    # ------------------------------------------------------------------
    def _maybe_cheat(self, message_type, payload):
        for kind, cheat_type in CHEAT_TYPES.items():
            if kind not in self.cheats or cheat_type != message_type:
                continue
            if kind in ("seed", "reveal"):
                if kind == "reveal" and payload.get("action") != "BUILD":
                    continue            # only a BUILD reveal can be checked (RFC 7.8)
                nonce = payload["nonce"]
                payload["nonce"] = nonce[:-1] + ("0" if nonce[-1] != "0" else "1")
            elif kind == "ring":
                payload["seat"] = (payload["seat"] + 1) % max(len(self.channels) + 1, 2)
            elif kind == "age":
                payload["shields"] += 3
            elif kind == "score":
                payload["military"] += 1      # total stays consistent -> SCORE_MISMATCH,
                payload["total"] += 1         # not MALFORMED_MESSAGE
            self.cheats.discard(kind)
            say("[CHEAT] Tampered with our {} on purpose: {}".format(
                MESSAGE_NAMES[message_type], payload))
        return payload

    def _send_bad_packet(self, peer_id):
        body = b'{"this is": not valid json'
        header = struct.pack(HEADER_FORMAT, PROTOCOL_VERSION, CARD_COMMIT, 0, 0,
                             self.lobby_id, self.my_id, len(body), 0, 0)
        self.game_sock.sendto(header + body, self.channels[peer_id]["address"])
        say("[FAULT] Sent an undecodable packet to {}".format(self.label(peer_id)))

    def _fault_command(self, words):
        cmd = words[0]
        if cmd == "silent":
            self.silent = True
            say("[FAULT] Silent: dropping everything in and out, like a crashed peer.")
        elif cmd == "mute-trade":
            self.mute_trade = not self.mute_trade
            say("[FAULT] mute-trade is now {}".format("ON" if self.mute_trade else "OFF"))
        elif cmd in ("badpacket", "phase") and len(words) == 2 and words[1].isdigit():
            peer_id = self.peer_of_seat(int(words[1]))
            if peer_id is None or peer_id == self.my_id:
                say("Bad seat.")
            elif cmd == "badpacket":
                self.outbox.put(lambda: self._send_bad_packet(peer_id))
            else:
                wrong = {"age": 3, "turn": 6, "action": "DISCARD", "nonce": "0" * 64}
                self.outbox.put(lambda: self.send_reliable_to(peer_id, CARD_REVEAL, wrong))
                say("[FAULT] Sending an out-of-phase CARD_REVEAL (Age 3 Turn 6) to {}".format(
                    self.label(peer_id)))
        elif cmd == "cheat" and len(words) == 2 and words[1] in CHEAT_TYPES:
            self.cheats.add(words[1])
            say("[FAULT] Our next {} will be tampered with.".format(
                MESSAGE_NAMES[CHEAT_TYPES[words[1]]]))
        else:
            say(FAULT_HELP)

    # ------------------------------------------------------------------
    # keyboard commands (Member 2's handle_command handles the draft ones)
    # ------------------------------------------------------------------
    def handle_command(self, line):
        chat = parse_chat_command(line)
        if chat is not None:
            self._chat_command(*chat)
            return True
        words = line.lower().split()
        cmd = words[0]
        if cmd == "quit":
            self.send_quit()
            return False
        if cmd in ("help", "?"):
            say(HELP)
            if self.faults:
                say(FAULT_HELP)
            return super().handle_command(line)
        if cmd in ("who", "peers"):
            self._show_who()
            return True
        if cmd == "rtt":
            self._show_rtt()
            return True
        if cmd == "errors":
            self._show_errors()
            return True
        if cmd == "verbose":
            self.verbose = (words[1] == "on") if len(words) > 1 else not self.verbose
            say("Verbose mode is now {}.".format("ON" if self.verbose else "OFF"))
            return True
        if self.faults and cmd in ("silent", "mute-trade", "badpacket", "phase", "cheat"):
            self._fault_command(words)
            return True
        return super().handle_command(line)

    def _show_who(self):
        if self.liveness is not None:
            say("Seats (live/disconnected):")
            for line in self.liveness.status_lines():
                say(line)
        else:
            say("Draft not started yet. Peers: " + ", ".join(
                self.label(pid) for pid in sorted(self.channels)) if self.channels else "Still in the lobby.")

    def _show_rtt(self):
        for peer_id in sorted(self.channels):
            est = self.rtt.get(peer_id)
            channel = self.channels[peer_id]
            if est:
                say("  {}: last {}ms, srtt {:.1f}ms, RTO {:.0f}ms{}".format(
                    self.label(peer_id), est["last_ms"], est["srtt"] * 1000,
                    channel.get("rto_est", RTO_INIT) * 1000, "  CHANNEL FAILED" if channel["failed"] else ""))
            else:
                say("  {}: no PONG yet{}".format(self.label(peer_id),
                                                 "  CHANNEL FAILED" if channel["failed"] else ""))

    def _show_errors(self):
        if self.liveness is None:
            say("No errors yet (draft not started).")
            return
        say("ERRORs sent/logged by us:")
        for code, seat, detail, incident in self.liveness.errors_sent or [("-", "-", "none", None)]:
            say("  {} seat {}: {}{}".format(code, seat, detail, " [" + incident + "]" if incident else ""))
        say("ERRORs received:")
        for sender, payload in self.liveness.errors_received or [("-", {"none": True})]:
            say("  from seat {}: {}".format(sender, payload))

    # ------------------------------------------------------------------
    # leaving
    # ------------------------------------------------------------------
    def send_quit(self):
        """DISCONNECT USER_QUIT, best-effort, once."""
        if self.quit_sent or not self.channels or not self.running:
            return
        self.quit_sent = True
        if self.liveness is not None:
            self.liveness.user_quit()
        else:
            self.broadcast_disconnect(make_disconnect(USER_QUIT))

    def leave(self):
        self.send_quit()        # also covers Ctrl+C
        super().leave()

    def _auto_wait(self):
        """--auto: play automatically, but still accept typed commands (chat, faults)."""
        threading.Thread(target=self._read_commands, daemon=True).start()
        done_at = None
        while (self.running and not self.quit_requested and not self.aborted
               and not self.rules.game_over):
            if self.engine is not None and self.engine.state == COMPLETE:
                done_at = done_at or time.monotonic()
                if time.monotonic() - done_at > 60:
                    say("[MEMBER 4] Gave up waiting for GAME_END (see the errors above).")
                    break
            time.sleep(0.2)
        deadline = time.monotonic() + 10          # let our last messages get ACKed
        while self.running and time.monotonic() < deadline and not self.channels_idle():
            time.sleep(0.1)
        time.sleep(1.0)

    def _read_commands(self):
        try:
            while self.running and not self.quit_requested:
                line = input().strip()
                if line and not self.handle_command(line):
                    self.quit_requested = True
        except (EOFError, KeyboardInterrupt, ValueError):
            pass


def main():
    parser = argparse.ArgumentParser(description="7WD peer with Member 4's error handling and chat")
    parser.add_argument("--name", required=True)
    parser.add_argument("--room", required=True)
    parser.add_argument("--verbose", action="store_true", help="print every packet sent and received")
    parser.add_argument("--both-sides", action="store_true")
    parser.add_argument("--auto", action="store_true", help="pick the first legal option automatically")
    parser.add_argument("--loss", type=float, default=0.0,
                        help="testing: drop this fraction of our outgoing game packets (e.g. 0.2)")
    parser.add_argument("--faults", action="store_true",
                        help="testing: enable the fault-injection commands (type 'help')")
    parser.add_argument("--cheat", default="",
                        help="testing: comma list of seed,ring,reveal,age,score to tamper with")
    parser.add_argument("--ping-interval", type=float, default=PING_INTERVAL)
    parser.add_argument("--turn-timeout", type=float, default=T_TURN_TIMEOUT,
                        help="seconds per barrier before a strike (RFC default 8). Use e.g. 60 when "
                             "people are playing by hand. EVERY peer must use the same value.")
    args = parser.parse_args()
    if not 0.0 <= args.loss < 1.0:
        parser.error("--loss must be between 0 and 1")
    cheats = [c for c in args.cheat.split(",") if c]
    for c in cheats:
        if c not in CHEAT_TYPES:
            parser.error("unknown --cheat {!r}; use {}".format(c, ",".join(CHEAT_TYPES)))
    Member4Peer(args.name, args.room, args.verbose, args.both_sides, args.auto,
                rules=Member3Rules(), loss=args.loss, faults=args.faults or bool(cheats),
                cheats=cheats, ping_interval=args.ping_interval,
                turn_timeout=args.turn_timeout).start()


if __name__ == "__main__":
    main()
