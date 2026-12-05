"""Phase 2 demo: full-mesh HELLO/HELLO_ACK over UDP after lobby consensus.

Python 3.9+. Works with the Step 19 lobby.py and Step 11 packet.py.
A local teaching/test implementation, not yet the whole 7WD protocol.
"""
import argparse
from collections import deque
import socket
import threading
import time

from lobby import LobbyPeer
from packet import create_packet, read_packet

HELLO = 0x05
HELLO_ACK = 0x06
PREGAME_DISCONNECT = 0x17
FLAG_ACK = 0x01
FLAG_RETRANSMIT = 0x02
RTO_INIT = 0.2
RTO_MAX = 3.2
RETRY_MAX = 6
# RFC 7WD-1 Section 10: HELLO join deadline.
T_JOIN_TIMEOUT = 10.0

def parse_pregame_disconnect(payload, valid_peer_ids):
    """Validate our pre-game extension to RFC 0x17 (peer_id, not seat)."""
    if not isinstance(payload, dict):
        raise ValueError("DISCONNECT payload must be a dictionary")
    if payload.get("reason") not in (
            "USER_QUIT", "TIMEOUT", "PROTOCOL_VIOLATION", "QUORUM_LOST"):
        raise ValueError("Invalid DISCONNECT reason")
    if type(payload.get("peer_id")) is not int or payload["peer_id"] not in valid_peer_ids:
        raise ValueError("Invalid pre-game peer ID")
    if payload.get("phase") not in ("HELLO", "SEED"):
        raise ValueError("Invalid pre-game phase")
    if "membership" in payload:
        members = payload["membership"]
        if (not isinstance(members, list) or len(members) < 3
                or any(type(p) is not int or p not in valid_peer_ids for p in members)
                or len(set(members)) != len(members)):
            raise ValueError("Invalid membership vote")
        if type(payload.get("recovery_round")) is not int or payload["recovery_round"] != 1:
            raise ValueError("Invalid recovery round")
        if payload.get("recovery_stage", "VOTE") not in ("VOTE", "READY"):
            raise ValueError("Invalid recovery stage")
    return payload
class HelloLobbyPeer(LobbyPeer):
    def __init__(self, name, room, verbose):
        super().__init__(name, room, verbose)
        self.handshake_started = False
        self.handshake_ready = False
        self.handshake_started_at = None
        self.join_timed_out = False
        self.join_aborted = False

        # Track participants excluded during HELLO recovery.
        self.disconnected_peers = set()

        self.channels = {}
        self.my_id = None
        # Pre-game membership agreement.
        # Each vote maps a manifest peer ID to a proposed surviving set.
        self.membership_votes = {}
        self.confirmed_membership = None
        self.membership_ready = {}
        self.recovery_phase = None
        self.recovery_reason = "TIMEOUT"
        self.recovery_started_at = None
        self.last_membership_broadcast = None
        self.recovery_timeout = 15.0
    def live_peer_ids(self):
        """Return active manifest peer IDs, including ourselves."""
        if self.my_id is None:
            return set()

        return (
            {self.my_id} | set(self.channels)
        ) - self.disconnected_peers
    def broadcast_membership_vote(self, proposed_ids, stage="VOTE"):
        """Best-effort repeated vote / READY, without consuming reliable sequence numbers."""
        proposed = sorted(set(proposed_ids))
        confirmed = self.confirmed_membership
        if confirmed is None:
            if not self.record_membership_vote(self.my_id, proposed):
                return False
        elif set(proposed) != set(confirmed):
            return False
        if stage == "READY":
            self.membership_ready[self.my_id] = frozenset(proposed)
        excluded = sorted(({self.my_id} | set(self.channels)) - set(proposed))
        if not excluded:
            return False
        payload = {
            "reason": self.recovery_reason,
            "peer_id": excluded[0],
            "phase": self.recovery_phase,
            "membership": proposed,
            "recovery_round": 1,
            "recovery_stage": stage,
        }
        for peer_id in sorted(set(proposed) - {self.my_id}):
            if self.channels[peer_id]["failed"]:
                continue
            self.transmit(peer_id, PREGAME_DISCONNECT, payload, 0)
        self.log("[MEMBERSHIP {}] Sent {}".format(stage, proposed))
        return True
    def on_pregame_disconnect(self, peer_id, payload):
        """A report is NOT proof; use local timeout or explicit self-quit evidence."""
        if self.join_aborted or getattr(self, "seed_finished", False):
            return
        # Member 4 sends an RFC-standard {reason: USER_QUIT} before seating.
        if isinstance(payload, dict) and payload.get("reason") == "USER_QUIT" and "peer_id" not in payload:
            payload = {"reason": "USER_QUIT", "peer_id": peer_id,
                       "phase": "SEED" if self.handshake_ready else "HELLO"}
        try:
            parse_pregame_disconnect(payload, {self.my_id} | set(self.channels))
        except ValueError as exc:
            self.log("[IGNORED] Invalid pre-game DISCONNECT:", exc)
            return
        if payload["reason"] == "USER_QUIT":
            if payload["peer_id"] != peer_id:
                self.log("[IGNORED] USER_QUIT must identify its sender")
                return
            if self.handshake_ready:
                if hasattr(self, "begin_seed_recovery"):
                    self.begin_seed_recovery({peer_id}, "USER_QUIT")
            else:
                self.begin_membership_recovery("HELLO", {peer_id}, "USER_QUIT")
            return
        if payload.get("phase") != self.recovery_phase or "membership" not in payload:
            return
        proposed = payload["membership"]
        if peer_id not in proposed or not self.record_membership_vote(peer_id, proposed):
            self.log("[IGNORED] Invalid or conflicting membership vote from", peer_id)
            return
        if payload.get("recovery_stage", "VOTE") == "READY":
            self.membership_ready[peer_id] = frozenset(proposed)
        self.log("[MEMBERSHIP VOTE] {} proposes {} ({})".format(
            peer_id, proposed, payload.get("recovery_stage", "VOTE")))
    def check_closed(self):
        """Extend the working lobby consensus without changing its behavior."""
        super().check_closed()
        with self.lock:
            if not self.closed or self.handshake_started:
                return
            self.handshake_started = True
            self.handshake_started_at = time.monotonic()
            # Manifest peer IDs: ascending lobby_peer_id, starting at 1.
            manifest = [(index, dict(self.roster[lobby_peer_id]))
                        for index, lobby_peer_id in enumerate(sorted(self.roster), 1)]
            self.my_id = next(index for index, entry in manifest
                              if entry["port"] == self.game_port and
                              entry["display_name"] == self.name)
            for index, entry in manifest:
                if index == self.my_id:
                    continue
                self.channels[index] = {
                    "address": (entry["host"], entry["port"]),
                    "name": entry["display_name"],
                    "next_seq": 1,
                    "expected_seq": 1,
                    "pending": None,
                    "queue": deque(),
                    "hello_received": False,
                    "hello_ack_received": False,
                    "hello_transport_acked": False,
                    "hello_ack_transport_acked": False,
                    "failed": False,
                }
        print("\n[DISCOVERING] My manifest peer ID:", self.my_id, flush=True)
        threading.Thread(target=self.game_loop, daemon=True).start()

    def log(self, text, *args):
        if self.verbose:
            print(text, *args, flush=True)

    def transmit(self, peer_id, message_type, payload, seq, flags=0, ack=0):
        channel = self.channels[peer_id]
        packet = create_packet(
            message_type=message_type, payload=payload,
            session_id=self.lobby_id, sender_id=self.my_id,
            sequence_number=seq, ack_number=ack, flags=flags
        )
        self.game_sock.sendto(packet, channel["address"])
        label = "ACK" if flags & FLAG_ACK else ("RETRANSMIT" if flags & FLAG_RETRANSMIT else "DATA")
        self.log("[SENT {}] to {} ({}) type=0x{:02x} seq={} ack={} flags=0x{:02x} payload={}".format(
            label, channel["name"], peer_id, message_type, seq, ack, flags, payload))

    def queue_reliable(self, peer_id, message_type):
        channel = self.channels[peer_id]
        if channel["failed"]:
            return
        channel["queue"].append((message_type, {}))
        self.send_next(peer_id)

    def send_next(self, peer_id):
        channel = self.channels[peer_id]
        if channel["pending"] is not None or not channel["queue"] or channel["failed"]:
            return
        message_type, payload = channel["queue"].popleft()
        seq = channel["next_seq"]
        channel["next_seq"] += 1
        channel["pending"] = {
            "type": message_type, "payload": payload, "seq": seq,
            "rto": RTO_INIT, "deadline": time.monotonic() + RTO_INIT,
            "timeouts": 0,
        }
        self.transmit(peer_id, message_type, payload, seq)

    def send_transport_ack(self, peer_id, ack_num, original_type):
        # In this prototype, the bare ACK uses the acknowledged message's Type.
        # The RFC does not explicitly assign a distinct bare-ACK Type.
        self.transmit(peer_id, original_type, None, 0, FLAG_ACK, ack_num)

    def process_ack(self, peer_id, ack_num):
        channel = self.channels[peer_id]
        pending = channel["pending"]
        if pending is None or ack_num != pending["seq"]:
            return
        if pending["type"] == HELLO:
            channel["hello_transport_acked"] = True
        elif pending["type"] == HELLO_ACK:
            channel["hello_ack_transport_acked"] = True
        self.log("[ACK CONFIRMED] from {} ({}) seq={}".format(
            channel["name"], peer_id, ack_num))
        channel["pending"] = None
        self.send_next(peer_id)

    def handle_message(self, message, source_address):
        if message["session_id"] != self.lobby_id.hex():
            return
        peer_id = message["sender_id"]

        # An aborted session must never resume.
        if self.join_aborted:
            return

        # Ignore all messages from disconnected participants.
        if peer_id in self.disconnected_peers:
            self.log("[IGNORED] Message from disconnected peer", peer_id)
            return

        if peer_id not in self.channels:
            return

        channel = self.channels[peer_id]
        if source_address != channel["address"]:
            self.log("[IGNORED] Unexpected address for peer", peer_id, source_address)
            return
        msg_type = message["message_type"]
        flags = message["flags"]
        seq = message["sequence_number"]
        self.log("[RECEIVED] from {} ({}) type=0x{:02x} seq={} ack={} flags=0x{:02x} payload={}".format(
            channel["name"], peer_id, msg_type, seq, message["ack_number"], flags, message["payload"]))

        if flags & FLAG_ACK and seq == 0:
            self.process_ack(peer_id, message["ack_number"])
            return
        if msg_type not in (HELLO, HELLO_ACK) or message["payload"] != {}:
            self.log("[IGNORED] Not a valid HELLO handshake message")
            return
        expected = channel["expected_seq"]
        if seq < expected:
            self.log("[DUPLICATE] from peer {} seq={}".format(peer_id, seq))
            self.send_transport_ack(peer_id, expected - 1, msg_type)
            return
        if seq > expected:
            self.log("[OUT OF ORDER] from peer {} seq={}".format(peer_id, seq))
            self.send_transport_ack(peer_id, expected - 1, msg_type)
            return
        # First arrival: acknowledge and deliver exactly once.
        channel["expected_seq"] += 1
        self.send_transport_ack(peer_id, seq, msg_type)
        if msg_type == HELLO:
            channel["hello_received"] = True
            print("[HELLO] Received from {} (peer {})".format(channel["name"], peer_id), flush=True)
            self.queue_reliable(peer_id, HELLO_ACK)
        else:
            channel["hello_ack_received"] = True
            print("[HELLO_ACK] Received from {} (peer {})".format(channel["name"], peer_id), flush=True)

    def retry_timed_out(self):
        now = time.monotonic()
        for peer_id, channel in self.channels.items():
            if peer_id in self.disconnected_peers or channel["failed"]:
                continue
            pending = channel["pending"]
            if not pending or now < pending["deadline"]:
                continue
            pending["timeouts"] += 1
            if pending["timeouts"] >= RETRY_MAX:
                channel["failed"] = True
                channel["pending"] = None
                channel["queue"].clear()
                print("[CHANNEL FAILED] Peer {} exhausted retries".format(peer_id), flush=True)
                continue
            pending["rto"] = min(pending["rto"] * 2, RTO_MAX)
            pending["deadline"] = now + pending["rto"]
            self.transmit(peer_id, pending["type"], pending["payload"],
                          pending["seq"], FLAG_RETRANSMIT)
    def on_join_timeout(self, missing_peers):
        """Called when HELLO does not complete before the join deadline."""
        print(
            "[JOIN TIMEOUT] HELLO incomplete for peers: {}".format(
                missing_peers
            ),
            flush=True
        )
    def abort_join(self, reason, disconnect_reason="QUORUM_LOST", subject_peer_id=None):
        """Fail closed; report the correct reason to the remaining peers."""
        if self.join_aborted:
            return
        self.join_aborted = True
        print("[SESSION ABORTED] {}".format(reason), flush=True)
        if self.my_id is not None:
            payload = {"reason": disconnect_reason,
                       "peer_id": self.my_id if subject_peer_id is None else subject_peer_id,
                       "phase": self.recovery_phase or ("SEED" if self.handshake_ready else "HELLO")}
            for peer_id in self.channels:
                try:
                    self.transmit(peer_id, PREGAME_DISCONNECT, payload, 0)
                except OSError:
                    pass
        if hasattr(self, "aborted"):
            self.aborted = True
        self.running = False
    def begin_membership_recovery(self, phase, missing, reason="TIMEOUT"):
        """Start a bounded agreement round after locally observed failure."""
        missing = set(missing) & set(self.channels)
        missing -= self.disconnected_peers
        if not missing or self.join_aborted:
            return False
        if phase not in ("HELLO", "SEED"):
            raise ValueError("Unknown recovery phase")
        if self.recovery_phase == phase and self.confirmed_membership is None:
            self.abort_join("Membership changed during an unconfirmed recovery round")
            return False
        self.disconnected_peers.update(missing)
        for pid in missing:
            ch = self.channels[pid]
            ch["failed"] = True
            ch["pending"] = None
            ch["queue"].clear()
        if len(self.live_peer_ids()) < 3:
            self.recovery_phase = phase
            self.abort_join("Fewer than three participants remain after {} failure".format(phase))
            return False
        self.recovery_phase = phase
        self.recovery_reason = reason if reason in ("TIMEOUT", "PROTOCOL_VIOLATION", "USER_QUIT") else "TIMEOUT"
        self.confirmed_membership = None
        self.membership_votes = {}
        self.membership_ready = {}
        self.recovery_started_at = time.monotonic()
        self.last_membership_broadcast = None
        if phase == "HELLO":
            self.join_timed_out = True
        print("[{} RECOVERY] Excluded {}; awaiting agreement from {}".format(
            phase, sorted(missing), sorted(self.live_peer_ids())), flush=True)
        return True

    def record_membership_vote(self, sender_id, proposed_ids):
        original = {self.my_id} | set(self.channels)
        if self.join_aborted or self.recovery_phase not in ("HELLO", "SEED"):
            return False
        if sender_id not in self.live_peer_ids():
            return False
        if not isinstance(proposed_ids, (list, tuple, set, frozenset)):
            return False
        if any(type(pid) is not int for pid in proposed_ids):
            return False
        proposed = frozenset(proposed_ids)
        if (len(proposed) != len(proposed_ids) or len(proposed) < 3
                or not proposed.issubset(original) or sender_id not in proposed):
            return False
        previous = self.membership_votes.get(sender_id)
        if previous is not None:
            return previous == proposed
        self.membership_votes[sender_id] = proposed
        return True
    def check_membership_agreement(self):
        if not self.recovery_phase or self.join_aborted:
            return None
        proposed = frozenset(self.live_peer_ids())
        if len(proposed) < 3:
            return None
        if self.recovery_phase == "HELLO":
            for pid in proposed - {self.my_id}:
                ch = self.channels[pid]
                if ch["failed"] or not all((
                        ch["hello_received"], ch["hello_ack_received"],
                        ch["hello_transport_acked"], ch["hello_ack_transport_acked"])):
                    return None
        if any(self.membership_votes.get(pid) != proposed for pid in proposed):
            return None
        return set(proposed)

    def complete_recovered_handshake(self, confirmed_peer_ids):
        confirmed = set(confirmed_peer_ids)
        original = {self.my_id} | set(self.channels)
        if (self.handshake_ready or self.join_aborted or not self.join_timed_out
                or not confirmed.issubset(original) or self.my_id not in confirmed
                or len(confirmed) < 3 or confirmed & self.disconnected_peers):
            return False
        for pid in confirmed - {self.my_id}:
            ch = self.channels[pid]
            if ch["failed"] or not all((
                    ch["hello_received"], ch["hello_ack_received"],
                    ch["hello_transport_acked"], ch["hello_ack_transport_acked"])):
                return False
        self.confirmed_membership = frozenset(confirmed)
        self.handshake_ready = True
        print("[HELLO RECOVERED] Active peer IDs: {}".format(sorted(confirmed)), flush=True)
        return True
    def check_membership_recovery(self):
        """Two-stage unanimous exchange. READY repeats during seed setup."""
        phase = self.recovery_phase
        if not phase or self.join_aborted:
            return
        now = time.monotonic()
        completed = self.confirmed_membership is not None
        if completed and getattr(self, "seed_finished", False):
            return
        if not completed and now - self.recovery_started_at >= self.recovery_timeout:
            self.abort_join("No unanimous {} recovery within {:.0f}s".format(
                phase, self.recovery_timeout))
            return
        proposed = self.live_peer_ids()
        if len(proposed) < 3:
            self.abort_join("Recovery quorum lost")
            return
        if completed:
            stage = "READY"
        else:
            agreed = self.check_membership_agreement()
            stage = "READY" if agreed == proposed else "VOTE"
        if (self.last_membership_broadcast is None
                or now - self.last_membership_broadcast >= 0.5):
            if self.broadcast_membership_vote(proposed, stage):
                self.last_membership_broadcast = now
        if completed or stage != "READY":
            return
        expected = frozenset(proposed)
        if any(self.membership_ready.get(pid) != expected for pid in proposed):
            return
        if phase == "HELLO":
            self.complete_recovered_handshake(proposed)
        elif hasattr(self, "complete_seed_recovery"):
            self.complete_seed_recovery(proposed)
    def check_handshake_ready(self):
        if self.join_aborted:
            return
        if self.recovery_phase:
            self.check_membership_recovery()
            return
        if self.handshake_ready:
            return
        if self.handshake_started_at is None:
            return
        if time.monotonic() - self.handshake_started_at >= T_JOIN_TIMEOUT:
            missing = [pid for pid, ch in self.channels.items() if ch["failed"] or not all((
                ch["hello_received"], ch["hello_ack_received"],
                ch["hello_transport_acked"], ch["hello_ack_transport_acked"]))]
            if missing:
                self.on_join_timeout(missing)
                self.begin_membership_recovery("HELLO", missing)
                return
        if not all(not ch["failed"] and all((
                ch["hello_received"], ch["hello_ack_received"],
                ch["hello_transport_acked"], ch["hello_ack_transport_acked"]))
                   for ch in self.channels.values()):
            return
        self.handshake_ready = True
        print("[HELLO] All peer channels established; seed ceremony next.", flush=True)

    def on_invalid_packet(self, data, address, exc):
        """Member 4: a game packet could not be decoded. Default is to print it;
        member4_peer.py overrides this to broadcast ERROR MALFORMED_MESSAGE."""
        print("[INVALID GAME PACKET]", exc, flush=True)

    def game_loop(self):
        self.game_sock.settimeout(0.05)
        for peer_id in sorted(self.channels):
            self.queue_reliable(peer_id, HELLO)
        while self.running:
            try:
                data, address = self.game_sock.recvfrom(2048)
                packet = read_packet(data)
                # Before seating, 0x17 is a best-effort pre-game control message.
                # The Member4 handler also supports this path if called directly.
                pid = packet["sender_id"]
                ch = self.channels.get(pid)
                if (packet["message_type"] == PREGAME_DISCONNECT
                        and packet["sequence_number"] == 0
                        and packet["flags"] == 0
                        and not getattr(self, "seed_finished", False)
                        and packet["session_id"] == self.lobby_id.hex()
                        and ch is not None and address == ch["address"]):
                    self.on_pregame_disconnect(pid, packet["payload"])
                else:
                    self.handle_message(packet, address)
            except socket.timeout:
                pass
            except (ValueError, UnicodeError, TypeError, KeyError) as exc:
                self.on_invalid_packet(data, address, exc)
            except OSError:
                break
            self.retry_timed_out()
            self.check_handshake_ready()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--room", required=True)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    HelloLobbyPeer(args.name, args.room, args.verbose).start()
