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
# Temporary testing value. Replace with the RFC's exact T_JOIN_TIMEOUT.
T_JOIN_TIMEOUT = 10.0

def parse_pregame_disconnect(payload, valid_peer_ids):
    """Validate DISCONNECT data before Wonder seats are assigned."""
    if not isinstance(payload, dict):
        raise ValueError("DISCONNECT payload must be a dictionary")

    if payload.get("reason") not in (
        "USER_QUIT",
        "TIMEOUT",
        "PROTOCOL_VIOLATION",
        "QUORUM_LOST",
    ):
        raise ValueError("Invalid DISCONNECT reason")

    peer_id = payload.get("peer_id")

    if type(peer_id) is not int or peer_id not in valid_peer_ids:
        raise ValueError("Invalid pre-game peer ID")

    if payload.get("phase") not in ("HELLO", "SEED"):
        raise ValueError("Invalid pre-game phase")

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
        self.recovery_started_at = None
        self.last_membership_broadcast = None
        self.recovery_timeout = 10.0
    def live_peer_ids(self):
        """Return active manifest peer IDs, including ourselves."""
        if self.my_id is None:
            return set()

        return (
            {self.my_id} | set(self.channels)
        ) - self.disconnected_peers
    def broadcast_membership_vote(self, proposed_ids):
        """Send our proposed HELLO membership to the other peers."""
        proposed = sorted(set(proposed_ids))

        if not self.record_membership_vote(self.my_id, proposed):
            return False

        excluded = sorted(
            ({self.my_id} | set(self.channels)) - set(proposed)
        )

        if not excluded:
            return False

        payload = {
            "reason": "TIMEOUT",
            "peer_id": excluded[0],
            "phase": "HELLO",
            "membership": proposed,
            "recovery_round": 1,
        }

        for peer_id in sorted(set(proposed) - {self.my_id}):
            channel = self.channels[peer_id]

            if channel["failed"]:
                continue

            self.transmit(
                peer_id,
                PREGAME_DISCONNECT,
                payload,
                0
            )

        print(
            "[MEMBERSHIP VOTE] Sent proposal: {}".format(proposed),
            flush=True
        )

        return True
    def on_pregame_disconnect(self, peer_id, payload):
        """Validate and log pre-game disconnection reports."""
        if self.join_aborted or getattr(self, "seed_finished", False):
            return

        valid_ids = {self.my_id} | set(self.channels)

        try:
            parse_pregame_disconnect(payload, valid_ids)
        except ValueError as exc:
            self.log("[IGNORED] Invalid pre-game DISCONNECT:", exc)
            return

        # A player may announce their own departure.
        # A report about someone else still requires independent evidence.
        if payload["reason"] == "USER_QUIT":
            if payload["peer_id"] != peer_id:
                self.log("[IGNORED] USER_QUIT must identify its sender")
                return
        if payload.get("phase") == "HELLO" and "membership" in payload:
            proposed_ids = payload["membership"]

            if payload.get("recovery_round") != 1:
                self.log("[IGNORED] Unsupported recovery round")
                return

            if not self.record_membership_vote(peer_id, proposed_ids):
                self.log("[IGNORED] Invalid or conflicting membership vote")
                return

            print(
                "[MEMBERSHIP VOTE] Peer {} proposes {}".format(
                    peer_id, sorted(proposed_ids)
                ),
                flush=True
            )

        print(
            "[PRE-GAME DISCONNECT] Peer {} reports peer {}: {} ({})".format(
                peer_id,
                payload["peer_id"],
                payload["reason"],
                payload["phase"]
            ),
            flush=True
        )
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
            pending = channel["pending"]
            if not pending or now < pending["deadline"]:
                continue
            pending["timeouts"] += 1
            if pending["timeouts"] >= RETRY_MAX:
                channel["failed"] = True
                channel["pending"] = None
                channel["queue"].clear()
                print("[CHANNEL FAILED] Peer {} exhausted retransmission retries; no session-wide disconnection declared.".format(peer_id), flush=True)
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
    def abort_join(self, reason):
        """Abort setup when too few participants remain."""
        if self.join_aborted:
            return

        self.join_aborted = True
        self.join_timed_out = True
        print(
            "[JOIN ABORTED] {}".format(reason),
            flush=True
        )
    def record_membership_vote(self, sender_id, proposed_ids):
        """Record a peer's proposed surviving membership."""
        original_ids = {self.my_id} | set(self.channels)

        if self.join_aborted or self.handshake_ready:
            return False

        if sender_id not in original_ids:
            return False

        if sender_id in self.disconnected_peers:
            return False

        if not isinstance(proposed_ids, (list, tuple, set)):
            return False

        if any(type(pid) is not int for pid in proposed_ids):
            return False

        proposed = set(proposed_ids)

        if not proposed.issubset(original_ids):
            return False

        if len(proposed) < 3 or sender_id not in proposed:
            return False

        # Reject duplicate entries in a list or tuple.
        if len(proposed) != len(proposed_ids):
            return False

        proposed = frozenset(proposed)

        # A participant cannot change its vote within this recovery round.
        previous = self.membership_votes.get(sender_id)

        if previous is not None:
            return previous == proposed

        self.membership_votes[sender_id] = proposed
        return True
    def check_membership_agreement(self):
        """Return the agreed membership only when all survivors match."""
        if not self.join_timed_out or self.join_aborted:
            return None

        proposed = frozenset(self.live_peer_ids())

        if len(proposed) < 3:
            return None

        # Every proposed survivor must have completed HELLO locally.
        for peer_id in proposed - {self.my_id}:
            channel = self.channels[peer_id]

            if channel["failed"] or not all((
                channel["hello_received"],
                channel["hello_ack_received"],
                channel["hello_transport_acked"],
                channel["hello_ack_transport_acked"],
            )):
                return None

        # All surviving peers must vote for exactly the same membership.
        for peer_id in proposed:
            if self.membership_votes.get(peer_id) != proposed:
                return None

        return set(proposed)

    def complete_recovered_handshake(self, confirmed_peer_ids):
        """Complete HELLO after surviving membership is confirmed."""
        confirmed = set(confirmed_peer_ids)
        original = {self.my_id} | set(self.channels)

        if self.handshake_ready or self.join_aborted:
            return False

        if not self.join_timed_out:
            return False

        if not confirmed.issubset(original):
            return False

        if self.my_id not in confirmed or len(confirmed) < 3:
            return False

        # Never restore a participant already excluded locally.
        if confirmed & self.disconnected_peers:
            return False

        # All locally retained peers must have completed HELLO.
        for peer_id in confirmed - {self.my_id}:
            channel = self.channels[peer_id]

            if channel["failed"]:
                return False

            if not all((
                channel["hello_received"],
                channel["hello_ack_received"],
                channel["hello_transport_acked"],
                channel["hello_ack_transport_acked"],
            )):
                return False

        self.disconnected_peers.update(original - confirmed)
        self.handshake_ready = True

        print(
            "[HELLO RECOVERED] Active peer IDs: {}".format(
                sorted(confirmed)
            ),
            flush=True
        )
        return True
    def check_membership_recovery(self):
        """Retry HELLO membership proposals while awaiting agreement."""
        if not self.join_timed_out:
            return

        if self.join_aborted or self.handshake_ready:
            return

        now = time.monotonic()

        if self.recovery_started_at is None:
            self.recovery_started_at = now

        # Avoid waiting indefinitely for membership agreement.
        if now - self.recovery_started_at >= self.recovery_timeout:
            self.abort_join(
                "Membership recovery could not be completed in time."
            )
            return

        proposed = self.live_peer_ids()

        if len(proposed) < 3:
            self.abort_join("Fewer than three participants remain.")
            return

        # DISCONNECT is unreliable, so resend the proposal periodically.
        if (
            self.last_membership_broadcast is None
            or now - self.last_membership_broadcast >= 0.5
        ):
            if self.broadcast_membership_vote(proposed):
                self.last_membership_broadcast = now
    def check_handshake_ready(self):
        if self.join_timed_out:
            self.check_membership_recovery()
            return

        if self.handshake_ready or self.join_aborted:
            return
        if self.handshake_started_at is not None:
            elapsed = time.monotonic() - self.handshake_started_at

            if elapsed >= T_JOIN_TIMEOUT:
                missing = [
                    peer_id
                    for peer_id, channel in self.channels.items()
                    if not (
                        channel["hello_received"]
                        and channel["hello_ack_received"]
                        and channel["hello_transport_acked"]
                        and channel["hello_ack_transport_acked"]
                    )
                ]


                if missing:
                    self.join_timed_out = True
                    self.disconnected_peers.update(missing)
                    self.on_join_timeout(missing)

                    remaining = 1 + len(self.channels) - len(self.disconnected_peers)

                    if remaining < 3:
                        self.abort_join(
                            "Only {} players remain after HELLO timeout; "
                            "minimum is 3.".format(remaining)
                        )
                    else:
                        print(
                            "[JOIN RECOVERY PENDING] {} players remain. "
                            "Waiting for coordinated membership recovery.".format(remaining),
                            flush=True
                        )

                    return
        if not all(channel["hello_received"] and
                   channel["hello_ack_received"] and
                   channel["hello_transport_acked"] and
                   channel["hello_ack_transport_acked"]
                   for channel in self.channels.values()):
            return
        self.handshake_ready = True
        print("\n" + "=" * 48, flush=True)
        print("ALL PEER CHANNELS ESTABLISHED!", flush=True)
        print("I am peer {} ({}). Connected to: {}".format(
            self.my_id, self.name,
            ", ".join("{} (ID {})".format(c["name"], i)
                      for i, c in sorted(self.channels.items()))), flush=True)
        print("=" * 48, flush=True)
        print("Handshake complete; the seed ceremony is next.", flush=True)

    def on_invalid_packet(self, data, address, exc):
        """Member 4: a game packet could not be decoded. Default is to print it;
        member4_peer.py overrides this to broadcast ERROR MALFORMED_MESSAGE."""
        print("[INVALID GAME PACKET]", exc, flush=True)

    def game_loop(self):
        # Every participant sends a directed, reliably-delivered HELLO
        # to every other manifest participant (full mesh).
        self.game_sock.settimeout(0.05)
        for peer_id in sorted(self.channels):
            self.queue_reliable(peer_id, HELLO)
        while self.running:
            try:
                data, address = self.game_sock.recvfrom(2048)
                packet = read_packet(data)
                self.handle_message(packet, address)
            except socket.timeout:
                pass
            except (ValueError, UnicodeError, TypeError, KeyError) as exc:
                self.on_invalid_packet(data, address, exc)   # Member 4: hook for MALFORMED_MESSAGE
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
