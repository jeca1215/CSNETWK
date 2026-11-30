

import argparse
import hashlib
import secrets
import time

from lobby_hello import HelloLobbyPeer, FLAG_ACK, HELLO, HELLO_ACK

SEED_COMMIT = 0x07
SEED_REVEAL = 0x08
RING_CONFIRM = 0x09
ERROR = 0x14
T_SEED_TIMEOUT = 10.0

# Exact card-database names from the professor's companion file.
WONDER_NAMES = (
    "Alexandria", "Babylon", "Ephesos", "Gizah",
    "Halikarnassus", "Olympia", "Rhodos"
)
GUILD_NAMES = (
    "Builders Guild", "Craftsmens Guild", "Magistrates Guild",
    "Philosophers Guild", "Scientists Guild", "Shipowners Guild",
    "Spies Guild", "Strategists Guild", "Traders Guild", "Workers Guild"
)


def sha256(data):
    return hashlib.sha256(data).digest()


def is_lower_hex(value, number_of_characters):
    return (isinstance(value, str) and len(value) == number_of_characters
            and all(c in "0123456789abcdef" for c in value))


class SeedLobbyPeer(HelloLobbyPeer):
    def __init__(self, name, room, verbose, both_sides=False):
        super().__init__(name, room, verbose)
        self.both_sides = both_sides
        self.seed_phase = "WAITING_FOR_HELLO"
        self.seed_nonce = None
        self.commits = {}            # manifest peer_id -> SHA-256 hex
        self.reveals = {}            # manifest peer_id -> nonce bytes
        self.ring_confirms = {}      # manifest peer_id -> payload
        self.seed_bytes = None
        self.ring = None
        self.seat_of = None
        self.wonder_for_seat = None
        self.selected_guilds = None
        self.barrier_started = None
        self.seed_finished = False
        self.failed_ceremony = False
        self.message_handlers = {}

    def active_seed_peers(self):
        """Return the manifest IDs still participating in seed setup."""
        return self.live_peer_ids()
    def register_handler(self, message_type, handler):
        """Register a handler for a game message type."""
    
        if not callable(handler):
            raise TypeError("Message handler must be callable")

        if message_type in (
            HELLO, HELLO_ACK,
            SEED_COMMIT, SEED_REVEAL,
            RING_CONFIRM, ERROR
        ):
            raise ValueError(
                "Message type 0x{:02x} is reserved".format(message_type)
            )

        if message_type in self.message_handlers:
            raise ValueError(
                "Message type 0x{:02x} already registered".format(message_type)
            )

        self.message_handlers[message_type] = handler


    def broadcast_reliable(self, message_type, payload):
        """Broadcast reliably to the appropriate active participants."""

        if not getattr(self, "seed_finished", False):
            # Before gameplay, exclude players removed during recovery.
            target_ids = self.active_seed_peers() - {self.my_id}
        else:
            # Preserve the existing gameplay broadcasting behavior.
            target_ids = set(self.channels)

        for peer_id in sorted(target_ids):
            ch = self.channels[peer_id]

            if ch["failed"]:
                continue

            ch["queue"].append((message_type, dict(payload)))
            self.send_next(peer_id)

    def start_seed(self):
        self.seed_phase = "COMMITTING"
        self.barrier_started = time.monotonic()
        self.seed_nonce = secrets.token_bytes(32)  # 256 bits
        commitment = sha256(self.seed_nonce).hex()
        self.commits[self.my_id] = commitment
        print("\n[SEED] HELLO channels ready. Starting commit ceremony.", flush=True)
        print("[SEED_COMMIT] My SHA-256 commitment:", commitment, flush=True)
        self.broadcast_reliable(SEED_COMMIT, {"commitment": commitment})

    def check_handshake_ready(self):
        """The inherited UDP event loop calls this on every iteration."""
        super().check_handshake_ready()
        if self.handshake_ready and self.seed_phase == "WAITING_FOR_HELLO":
            self.start_seed()
        if self.handshake_ready and not self.failed_ceremony:
            self.check_seed_progress()

    def report_invalid(self, peer_id, reason):
        """Log and announce a protocol violation (full handling comes later)."""
        if self.failed_ceremony:
            return
        self.failed_ceremony = True
        self.seed_phase = "ERROR"
        print("\n[PROTOCOL VIOLATION] Peer {}: {}".format(peer_id, reason), flush=True)
        payload = {
            "code": "COMMITMENT_MISMATCH" if "commitment" in reason.lower()
                    else "RING_MISMATCH",
            "offending_peer": self.seat_of.get(peer_id, 0) if self.seat_of else 0,
            "detail": reason,
        }
        self.broadcast_reliable(ERROR, payload)

    def handle_message(self, message, source_address):
        # The inherited handler owns HELLO, HELLO_ACK and transport-only ACKs.
        msg_type = message["message_type"]
        if (msg_type in (HELLO, HELLO_ACK)
                or (message["flags"] & FLAG_ACK and
                    message["sequence_number"] == 0)):
            return super().handle_message(message, source_address)

        if message["session_id"] != self.lobby_id.hex():
            return
        peer_id = message["sender_id"]
        ch = self.channels.get(peer_id)
        if ch is None or source_address != ch["address"]:
            return

        seq = message["sequence_number"]
        flags = message["flags"]
        payload = message["payload"]
        self.log("[RECEIVED] from {} ({}) type=0x{:02x} seq={} ack={} flags=0x{:02x} payload={}".format(
            ch["name"], peer_id, msg_type, seq, message["ack_number"], flags, payload))

        if msg_type not in (SEED_COMMIT, SEED_REVEAL, RING_CONFIRM, ERROR):
            if msg_type not in self.message_handlers:
                self.log("[IGNORED] Unknown game message type", msg_type)
                return
        if seq < ch["expected_seq"]:
            self.log("[DUPLICATE] From peer {} seq={}".format(peer_id, seq))
            self.send_transport_ack(peer_id, ch["expected_seq"] - 1, msg_type)
            return
        if seq > ch["expected_seq"]:
            self.log("[OUT OF ORDER] From peer {} seq={}".format(peer_id, seq))
            self.send_transport_ack(peer_id, ch["expected_seq"] - 1, msg_type)
            return

        # This is the next reliable message; acknowledge and deliver once.
        ch["expected_seq"] += 1
        self.send_transport_ack(peer_id, seq, msg_type)

        if msg_type == SEED_COMMIT:
            commitment = payload.get("commitment")
            if not is_lower_hex(commitment, 64):
                self.report_invalid(peer_id, "Malformed seed commitment")
                return
            old = self.commits.get(peer_id)
            if old is not None and old != commitment:
                self.report_invalid(peer_id, "Conflicting seed commitment")
                return
            self.commits[peer_id] = commitment
            print("[SEED_COMMIT] Received from {} (peer {})".format(
                ch["name"], peer_id), flush=True)

        elif msg_type == SEED_REVEAL:
            nonce_hex = payload.get("nonce")
            if not is_lower_hex(nonce_hex, 64):
                self.report_invalid(peer_id, "Malformed seed reveal")
                return
            nonce = bytes.fromhex(nonce_hex)
            commitment = self.commits.get(peer_id)
            if commitment is None:
                self.report_invalid(peer_id, "Seed reveal without commitment")
                return
            if sha256(nonce).hex() != commitment:
                self.report_invalid(peer_id, "Seed commitment mismatch")
                return
            old = self.reveals.get(peer_id)
            if old is not None and old != nonce:
                self.report_invalid(peer_id, "Conflicting seed reveal")
                return
            self.reveals[peer_id] = nonce
            print("[SEED_REVEAL] Verified {} (peer {})".format(
                ch["name"], peer_id), flush=True)

        elif msg_type == RING_CONFIRM:
            if (not isinstance(payload.get("seat"), int) or
                    not isinstance(payload.get("wonder_board"), str) or
                    payload.get("wonder_side") not in ("A", "B")):
                self.report_invalid(peer_id, "Malformed ring confirmation")
                return
            self.ring_confirms[peer_id] = payload
            print("[RING_CONFIRM] Received from {} (peer {})".format(
                ch["name"], peer_id), flush=True)

        elif msg_type == ERROR:
            self.failed_ceremony = True
            self.seed_phase = "ERROR"
            print("[ERROR] Report from peer {}: {}".format(peer_id, payload), flush=True)
        else:
            handler = self.message_handlers.get(msg_type)
            if handler is not None:
                handler(peer_id, payload)

    def check_seed_progress(self):
        if self.seed_phase not in ("COMMITTING", "REVEALING", "CONFIRMING"):
            return
        now = time.monotonic()
        if now - self.barrier_started > T_SEED_TIMEOUT:
            self.failed_ceremony = True
            missing = self.active_seed_peers()
            if self.seed_phase == "COMMITTING":
                missing -= set(self.commits)
            elif self.seed_phase == "REVEALING":
                missing -= set(self.reveals)
            else:
                missing -= set(self.ring_confirms)
            print("\n[SEED TIMEOUT] Missing peers {} during {}. Stopping this prototype.".format(
                sorted(missing), self.seed_phase), flush=True)
            print("Full drop/disconnection consensus will be implemented later.", flush=True)
            return

        all_ids = self.active_seed_peers()
        if self.seed_phase == "COMMITTING" and all_ids <= set(self.commits):
            self.seed_phase = "REVEALING"
            self.barrier_started = now
            self.reveals[self.my_id] = self.seed_nonce
            print("\n[SEED] All commitments received. Revealing my nonce.", flush=True)
            self.broadcast_reliable(SEED_REVEAL, {"nonce": self.seed_nonce.hex()})

        if self.seed_phase == "REVEALING" and all_ids <= set(self.reveals):
            for pid in all_ids:
                if sha256(self.reveals[pid]).hex() != self.commits[pid]:
                    self.report_invalid(pid, "Seed commitment mismatch")
                    return
            self.derive_game_setup()
            self.seed_phase = "CONFIRMING"
            self.barrier_started = now
            own = self.ring_confirmation(self.my_id)
            self.ring_confirms[self.my_id] = own
            print("[SEED] All reveals verified. Computing ring and Wonders.", flush=True)
            self.broadcast_reliable(RING_CONFIRM, own)

        if self.seed_phase == "CONFIRMING":
            for pid, confirm in self.ring_confirms.items():
                if confirm != self.ring_confirmation(pid):
                    self.report_invalid(pid, "Ring/Wonder confirmation mismatch")
                    return
            if all_ids <= set(self.ring_confirms):
                self.seed_phase = "COMPLETE"
                self.seed_finished = True
                self.print_final_setup()

    def derive_game_setup(self):
        """All peers derive identical results from the same public seed."""
        ids = sorted(self.active_seed_peers())
        self.seed_bytes = sha256(b"".join(self.reveals[pid] for pid in ids))

        # RFC 7.6: one-byte unsigned manifest peer ID in ring hash.
        self.ring = sorted(ids, key=lambda pid: sha256(self.seed_bytes + bytes([pid])))
        self.seat_of = {pid: index for index, pid in enumerate(self.ring)}

        board_order = sorted(
            WONDER_NAMES,
            key=lambda name: sha256(self.seed_bytes + name.encode("utf-8"))
        )
        self.wonder_for_seat = {}
        for seat, board in enumerate(board_order[:len(ids)]):
            side = "A"
            if self.both_sides:
                side_hash = sha256(self.seed_bytes + board.encode("utf-8") + b"side")
                side = "B" if side_hash[-1] & 1 else "A"
            self.wonder_for_seat[seat] = (board, side)

        self.selected_guilds = sorted(
            GUILD_NAMES,
            key=lambda name: sha256(self.seed_bytes + name.encode("utf-8"))
        )[:len(ids) + 2]

    def ring_confirmation(self, peer_id):
        seat = self.seat_of[peer_id]
        board, side = self.wonder_for_seat[seat]
        return {"seat": seat, "wonder_board": board, "wonder_side": side}

    def print_final_setup(self):
        print("\n" + "=" * 58, flush=True)
        print("SEED CEREMONY COMPLETE: ALL PEERS AGREED!", flush=True)
        print("Shared seed:", self.seed_bytes.hex(), flush=True)
        print("Ring order (seat: player / Wonder):", flush=True)
        for seat, pid in enumerate(self.ring):
            name = self.name if pid == self.my_id else self.channels[pid]["name"]
            board, side = self.wonder_for_seat[seat]
            print("  Seat {}: {} (peer {}) — {} Side {}".format(
                seat, name, pid, board, side), flush=True)
        print("Selected Guilds ({}): {}".format(
            len(self.selected_guilds), ", ".join(self.selected_guilds)), flush=True)
        print("=" * 58, flush=True)
        print("Deck construction and seeded shuffling are the next step.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--room", required=True)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--both-sides", action="store_true",
                        help="Use seed-derived A/B Wonder sides; all peers must agree")
    args = parser.parse_args()
    SeedLobbyPeer(args.name, args.room, args.verbose, args.both_sides).start()
