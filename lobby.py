"""7WD lobby prototype: UDP presence, leave, roster agreement and manifest.
Python 3.9 compatible. Run 3 processes with distinct --name and same --room.
"""
import argparse
import hashlib
import json
import secrets
import socket
import threading
import time

from packet import create_packet, read_packet, create_session_id

LOBBY_PORT = 7777
BROADCAST = "255.255.255.255"
ANNOUNCE_INTERVAL = 2.0
LOBBY_QUIET = 3.0
LOBBY_STALE = 6.0
LOBBY_TIMEOUT = 120.0
MIN_PLAYERS = 3
MAX_PLAYERS = 7

def get_local_ip():
    """Determine the local IPv4 address used for LAN communication."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()

def participants_hash(participants):
    """Canonical bytes for the RFC's underspecified 'hash of that list'."""
    raw = json.dumps(sorted(participants), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class LobbyPeer:
    def __init__(self, name, room, verbose):
        self.name, self.room, self.verbose = name, room, verbose
        self.local_ip = get_local_ip()
        self.lobby_id = create_session_id(room)
        self.lobby_peer_id = secrets.token_hex(16)
        self.running = True
        self.closed = False
        self.lock = threading.RLock()
        self.started = time.monotonic()
        self.last_change = self.started
        self.last_vote = 0.0
        self.proposal = None
        self.acks = set()
        self.forced_at = None
        self.address_to_id = {}

        # Dedicated post-lobby UDP socket.
        # Bind to all local interfaces to support LAN multiplayer.
        self.game_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.game_sock.bind(("0.0.0.0", 0))
        self.game_port = self.game_sock.getsockname()[1]

        # All instances listen for broadcast on the same well-known port.
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        self.sock.bind(("", LOBBY_PORT))
        self.sock.settimeout(0.2)

        # Separate, stable source port lets us identify who sent START_ACK.
        # The ACK payload itself contains a hash, but no lobby_peer_id.
        self.tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.tx_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.tx_sock.bind(("", 0))

        self.roster = {
            self.lobby_peer_id: {
                "display_name": name, "host": self.local_ip,
                "port": self.game_port, "last_seen": self.started
            }
        }

    def send_lobby(self, msg_type, payload):
        packet = create_packet(
            message_type=msg_type, payload=payload,
            session_id=self.lobby_id, sender_id=0xFFFF,
            sequence_number=0
        )
        self.tx_sock.sendto(packet, (BROADCAST, LOBBY_PORT))
        if self.verbose:
            print("\n[SENT]", hex(msg_type), payload, flush=True)

    def show_roster(self):
        with self.lock:
            players = sorted(p["display_name"] for p in self.roster.values())
        print("\n[ROSTER]", len(players), "player(s):", ", ".join(players), flush=True)

    def reset_agreement(self):
        # Call only with lock held when membership changes.
        self.last_change = time.monotonic()
        self.proposal = None
        self.acks.clear()
        self.last_vote = 0.0

    def propose(self, force=False):
        with self.lock:
            if self.closed or not MIN_PLAYERS <= len(self.roster) <= MAX_PLAYERS:
                return
            participants = sorted(self.roster)
            if self.proposal != participants:
                self.proposal = participants
                self.acks = {self.lobby_peer_id}  # Count our own ACK locally.
            self.last_vote = time.monotonic()
            digest = participants_hash(participants)
        print("\n[START VOTE]", len(participants), "participants", flush=True)
        self.send_lobby(0x03, {"participants": participants})
        # Explicitly broadcast our ACK so *other* peers can count us.
        self.send_lobby(0x04, {"participants_hash": digest})
        self.check_closed()

    def check_closed(self):
        with self.lock:
            if self.closed or self.proposal is None:
                return
            if not set(self.proposal).issubset(self.acks):
                return
            if sorted(self.roster) != self.proposal:
                return
            self.closed = True
            manifest = [(i, peer_id, self.roster[peer_id])
                        for i, peer_id in enumerate(self.proposal, start=1)]
        print("\n" + "=" * 45, flush=True)
        print("LOBBY CLOSED: ALL PLAYERS AGREED!", flush=True)
        for peer_id, lobby_id, entry in manifest:
            print("Peer ID {}: {} (game port {})".format(
                peer_id, entry["display_name"], entry["port"]), flush=True)
        print("=" * 45, flush=True)
        print("This is the agreed manifest; HELLO channels are next.", flush=True)

    def receive_loop(self):
        while self.running and not self.closed:
            try:
                data, address = self.sock.recvfrom(2048)
                msg = read_packet(data)
                if (msg["session_id"] != self.lobby_id.hex() or
                        msg["sender_id"] != 0xFFFF):
                    continue
                msg_type, payload = msg["message_type"], msg["payload"]
                if self.verbose:
                    print("\n[RECEIVED]", hex(msg_type), "from", address,
                          payload, flush=True)

                if msg_type == 0x01:
                    pid = payload.get("lobby_peer_id")
                    if pid == self.lobby_peer_id:
                        continue
                    name, host, port = (payload.get("display_name"),
                                        payload.get("host"), payload.get("port"))
                    if (not isinstance(pid, str) or len(pid) != 32 or
                            not all(c in "0123456789abcdef" for c in pid) or
                            not isinstance(name, str) or not name or
                            not isinstance(host, str) or not host or
                            type(port) is not int or not 1 <= port <= 65535):
                        continue
                    with self.lock:
                        if pid not in self.roster and len(self.roster) >= MAX_PLAYERS:
                            continue
                        is_new = pid not in self.roster
                        self.roster[pid] = {
                            "display_name": name,
                            "host": address[0],
                            "port": port,
                            "last_seen": time.monotonic()
                        }
                        self.address_to_id[address] = pid
                        if is_new:
                            self.reset_agreement()
                    if is_new:
                        print("\n[JOINED]", name, flush=True)
                        self.show_roster()

                elif msg_type == 0x02:
                    pid = payload.get("lobby_peer_id")
                    with self.lock:
                        if pid != self.address_to_id.get(address):
                            continue
                        old = self.roster.pop(pid, None)
                        self.address_to_id.pop(address, None)
                        if old:
                            self.reset_agreement()
                    if old:
                        print("\n[LEFT]", old["display_name"], flush=True)
                        self.show_roster()

                elif msg_type == 0x03:
                    participants = payload.get("participants")
                    if not isinstance(participants, list):
                        continue
                    with self.lock:
                        matching = (participants == sorted(self.roster) and
                                    MIN_PLAYERS <= len(participants) <= MAX_PLAYERS)
                        if matching:
                            if self.proposal != participants:
                                self.proposal = participants[:]
                                self.acks = {self.lobby_peer_id}
                            digest = participants_hash(participants)
                    if matching:
                        self.send_lobby(0x04, {"participants_hash": digest})
                        self.check_closed()

                elif msg_type == 0x04:
                    digest = payload.get("participants_hash")
                    with self.lock:
                        sender = self.address_to_id.get(address)
                        if (sender is None or self.proposal is None or
                                sender not in self.proposal or
                                digest != participants_hash(self.proposal)):
                            continue
                        self.acks.add(sender)
                        print("\n[START ACK] From", self.roster[sender]["display_name"],
                              "({}/{})".format(len(self.acks), len(self.proposal)), flush=True)
                    self.check_closed()

            except socket.timeout:
                pass
            except (ValueError, UnicodeError, KeyError, TypeError) as exc:
                print("[INVALID PACKET]", exc, flush=True)
            except OSError:
                if self.running:
                    print("[SOCKET ERROR] Listener stopped.", flush=True)
                break

    def timer_loop(self):
        next_announce = 0.0
        while self.running and not self.closed:
            now = time.monotonic()
            if now >= next_announce:
                self.send_lobby(0x01, {
                    "lobby_peer_id": self.lobby_peer_id,
                    "display_name": self.name,
                    "host": self.local_ip, "port": self.game_port
                })
                next_announce = now + ANNOUNCE_INTERVAL

            with self.lock:
                removed = [pid for pid, p in self.roster.items()
                           if pid != self.lobby_peer_id and
                           now - p["last_seen"] > LOBBY_STALE]
                for pid in removed:
                    self.roster.pop(pid)
                    for addr, owner in list(self.address_to_id.items()):
                        if owner == pid:
                            self.address_to_id.pop(addr)
                if removed:
                    self.reset_agreement()
                count = len(self.roster)
                quiet = now - self.last_change >= LOBBY_QUIET
                vote_due = now - self.last_vote >= LOBBY_QUIET

            if removed:
                self.show_roster()
            if now - self.started >= LOBBY_TIMEOUT and self.forced_at is None:
                if count < MIN_PLAYERS:
                    print("\n[TIMEOUT] Not enough players; leaving.", flush=True)
                    self.leave()
                    return
                self.forced_at = now
                self.propose(force=True)
            elif self.forced_at is not None:
                if now - self.forced_at >= LOBBY_QUIET and not self.closed:
                    print("\n[TIMEOUT] Forced vote failed; leaving.", flush=True)
                    self.leave()
                    return
            elif MIN_PLAYERS <= count <= MAX_PLAYERS and quiet and vote_due:
                self.propose()
            time.sleep(0.1)

    def leave(self):
        if not self.running:
            return
        try:
            if not self.closed:
                self.send_lobby(0x02, {"lobby_peer_id": self.lobby_peer_id})
        except OSError:
            pass
        self.running = False
        self.sock.close()
        self.tx_sock.close()
        self.game_sock.close()

    def start(self):
        print("7WD Lobby", self.name, "room:", self.room, flush=True)
        print("Lobby port:", LOBBY_PORT, "Game port:", self.game_port, flush=True)
        self.show_roster()
        threading.Thread(target=self.receive_loop, daemon=True).start()
        threading.Thread(target=self.timer_loop, daemon=True).start()
        try:
            while self.running:
                command = input("\nType 'quit' to stop: ").strip().lower()
                if command == "quit":
                    break
        except (KeyboardInterrupt, EOFError):
            pass
        finally:
            self.leave()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--room", required=True)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    LobbyPeer(args.name, args.room, args.verbose).start()
