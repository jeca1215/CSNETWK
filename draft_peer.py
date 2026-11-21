"""Peer that runs the lobby, seed setup and then the full draft.
Member 2 - Yessica

Builds on Member 1's DealLobbyPeer. Draft messages (0x0A-0x0D) are handled
here because lobby_seed.py ignores types it doesn't know without ACKing them,
so the seq/ACK checks are repeated for those types. Everything else still goes
to Member 1's handler, and all sending goes through Member 1's reliable channels.

Usage (run 3-7 copies with the same room):
    python draft_peer.py --name Alice --room cs-netwk-w3 [--auto] [--verbose]
"""

import argparse
import threading
import time

from draft_engine import COMPLETE, DraftEngine
from draft_interfaces import LivenessInterface, PendingMember3Rules
from draft_protocol import BUILD, DISCARD, DRAFT_MESSAGE_TYPES, ERROR, WONDER_STAGE
from lobby_deal import DealLobbyPeer
from lobby_hello import FLAG_ACK

ACTION_WORDS = {"b": BUILD, "build": BUILD, "w": WONDER_STAGE, "wonder": WONDER_STAGE,
                "wonder_stage": WONDER_STAGE, "d": DISCARD, "discard": DISCARD}


def say(text):
    print(text, flush=True)


class _PeerTransport:
    """Adapts Member 1's reliable channels to the engine's transport interface."""

    def __init__(self, peer):
        self.peer = peer

    def broadcast(self, msg_type, payload):
        self.peer.broadcast_reliable(msg_type, payload)       # Member 1

    def send_to_seat(self, seat, msg_type, payload):
        peer_id = self.peer.ring[seat]
        channel = self.peer.channels[peer_id]
        if channel["failed"]:
            # Failed channels are never retried (RFC 6.3), so just warn.
            say("[CHANNEL FAILED] Cannot deliver type 0x{:02x} to seat {} (peer {}). "
                "This turn will stall until Member 4's disconnection handling acts."
                .format(msg_type, seat, peer_id))
            return
        channel["queue"].append((msg_type, dict(payload)))   # Member 1 queue
        self.peer.send_next(peer_id)                         # Member 1 ARQ

    def report_violation(self, seat, code, detail):
        self.peer.broadcast_reliable(ERROR, {"code": code, "offending_peer": seat,
                                             "detail": detail})


class DraftPeer(DealLobbyPeer):
    def __init__(self, name, room, verbose, both_sides=False, auto=False, rules=None):
        super().__init__(name, room, verbose, both_sides)
        self.auto = auto
        self.rules = rules or PendingMember3Rules()
        self.engine = None
        self.early_messages = []      # draft messages that arrive before we're set up

    # setup: runs on Member 1's network thread once RING_CONFIRMs agree
    def print_final_setup(self):
        super().print_final_setup()     # Member 1 + deck generation output
        k = len(self.ring)
        seat = self.seat_of[self.my_id]
        self.engine = DraftEngine(
            db=self.database, num_players=k, my_seat=seat, age_decks=self.age_decks,
            rules=self.rules, transport=_PeerTransport(self),
            liveness=LivenessInterface(k, say), wonder_for_seat=self.wonder_for_seat,
            auto=self.auto, log=say)
        say("\n[DRAFT] Starting draft as seat {} of {}{}".format(
            seat, k, " (auto-play)" if self.auto else ""))
        self.engine.start()
        pending, self.early_messages = self.early_messages, []
        for args in pending:
            self.dispatch(*args)

    def check_handshake_ready(self):
        # Called by Member 1's game_loop on every iteration (~50 ms).
        super().check_handshake_ready()
        if self.engine is not None:
            self.engine.tick()

    # receive path for draft (and Member 3-registered) message types
    def owned_types(self):
        return DRAFT_MESSAGE_TYPES | self.rules.message_types()

    def handle_message(self, message, source_address):
        msg_type = message["message_type"]
        flags = message["flags"]
        seq = message["sequence_number"]
        if (flags & FLAG_ACK and seq == 0) or msg_type not in self.owned_types():
            return super().handle_message(message, source_address)   # Member 1

        if message["session_id"] != self.lobby_id.hex():
            return
        peer_id = message["sender_id"]
        ch = self.channels.get(peer_id)
        if ch is None or source_address != ch["address"]:
            self.log("[IGNORED] draft message from unexpected peer/address", peer_id, source_address)
            return
        self.log("[RECEIVED] from {} ({}) type=0x{:02x} seq={} ack={} flags=0x{:02x} payload={}".format(
            ch["name"], peer_id, msg_type, seq, message["ack_number"], flags, message["payload"]))
        if flags & FLAG_ACK:
            self.process_ack(peer_id, message["ack_number"])   # piggy-backed ACK
        if seq < ch["expected_seq"]:
            self.log("[DUPLICATE] From peer {} seq={}".format(peer_id, seq))
            self.send_transport_ack(peer_id, ch["expected_seq"] - 1, msg_type)
            return
        if seq > ch["expected_seq"]:
            self.log("[OUT OF ORDER] From peer {} seq={}".format(peer_id, seq))
            self.send_transport_ack(peer_id, ch["expected_seq"] - 1, msg_type)
            return
        ch["expected_seq"] += 1
        self.send_transport_ack(peer_id, seq, msg_type)
        self.dispatch(peer_id, msg_type, message["payload"])

    def dispatch(self, peer_id, msg_type, payload):
        if self.engine is None:
            self.log("[BUFFERED] type 0x{:02x} from peer {} (draft not started yet)".format(
                msg_type, peer_id))
            self.early_messages.append((peer_id, msg_type, payload))
            return
        seat = self.seat_of.get(peer_id)
        if msg_type in DRAFT_MESSAGE_TYPES:
            self.engine.on_message(seat, msg_type, payload)
        else:
            self.rules.on_message(seat, msg_type, payload)    # Member 3

    # user interface (main thread)
    def channels_idle(self):
        return all(c["pending"] is None and not c["queue"] for c in self.channels.values())

    def start(self):
        # Same as LobbyPeer.start() but with draft commands.
        say("7WD Draft Peer {} room: {}".format(self.name, self.room))
        say("Lobby port: {} Game port: {}".format(7777, self.game_port))
        self.show_roster()
        threading.Thread(target=self.receive_loop, daemon=True).start()
        threading.Thread(target=self.timer_loop, daemon=True).start()
        try:
            if self.auto:
                self._auto_wait()
            else:
                self._command_loop()
        except (KeyboardInterrupt, EOFError):
            pass
        finally:
            self.leave()

    def _auto_wait(self):
        while self.running and not (self.engine and self.engine.state == COMPLETE):
            time.sleep(0.2)
        deadline = time.monotonic() + 10      # let our last messages get ACKed
        while self.running and time.monotonic() < deadline and not self.channels_idle():
            time.sleep(0.1)
        time.sleep(1.0)

    def _command_loop(self):
        say("Commands: '<n> <build|wonder|discard>', 'hand', 'help', 'quit'")
        while self.running:
            line = input().strip().lower()
            if not line:
                continue
            if line == "quit":
                return
            if line in ("help", "?"):
                say("Commands: '<n> <build|wonder|discard>', 'hand', 'quit'")
                continue
            if self.engine is None:
                say("Draft has not started yet (lobby/seed phase in progress).")
                continue
            if line in ("hand", "status"):
                say(self.engine.status())
                if self.engine.awaiting_choice:
                    say(self.engine.choice_prompt())
                continue
            parts = line.split()
            if len(parts) != 2 or not parts[0].isdigit() or parts[1] not in ACTION_WORDS:
                say("Unrecognised. Example: '2 discard'")
                continue
            if not self.engine.awaiting_choice:
                say("Not your choice right now ({}).".format(self.engine.state))
                continue
            self.engine.submit_choice(int(parts[0]), ACTION_WORDS[parts[1]])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--room", required=True)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--both-sides", action="store_true")
    parser.add_argument("--auto", action="store_true",
                        help="pick the first legal option automatically (testing)")
    args = parser.parse_args()
    DraftPeer(args.name, args.room, args.verbose, args.both_sides, args.auto).start()
