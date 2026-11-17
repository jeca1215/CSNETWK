
import argparse
import secrets
import socket
import threading
import time

from packet import create_packet, read_packet, create_session_id

LOBBY_PORT = 7777
BROADCAST_ADDRESS = "255.255.255.255"
ANNOUNCE_INTERVAL = 2
STALE_TIMEOUT = 6


class LobbyPeer:
    def __init__(self, name, room, verbose):
        self.name = name
        self.room = room
        self.verbose = verbose
        self.running = True

        self.lobby_id = create_session_id(room)
        self.lobby_peer_id = secrets.token_hex(16)

        # Separate game socket, not used for lobby messages
        self.game_socket = socket.socket(
            socket.AF_INET, socket.SOCK_DGRAM
        )
        self.game_socket.bind(("127.0.0.1", 0))
        self.game_port = self.game_socket.getsockname()[1]

        # Shared lobby broadcast port
        self.sock = socket.socket(
            socket.AF_INET, socket.SOCK_DGRAM
        )
        self.sock.setsockopt(
            socket.SOL_SOCKET, socket.SO_REUSEADDR, 1
        )
        self.sock.setsockopt(
            socket.SOL_SOCKET, socket.SO_REUSEPORT, 1
        )
        self.sock.setsockopt(
            socket.SOL_SOCKET, socket.SO_BROADCAST, 1
        )
        self.sock.bind(("", LOBBY_PORT))
        self.sock.settimeout(0.5)

        self.lock = threading.Lock()

        self.roster = {
            self.lobby_peer_id: {
                "name": self.name,
                "host": "127.0.0.1",
                "port": self.game_port,
                "last_seen": time.monotonic()
            }
        }

    def send_lobby(self, msg_type, payload):
        packet = create_packet(
            message_type=msg_type,
            payload=payload,
            session_id=self.lobby_id,
            sender_id=0xFFFF,
            sequence_number=0
        )

        self.sock.sendto(
            packet, (BROADCAST_ADDRESS, LOBBY_PORT)
        )

        if self.verbose:
            print("\n[SENT]", hex(msg_type), payload)

    def show_roster(self):
        with self.lock:
            players = [p["name"] for p in self.roster.values()]

        print("\n--- LOBBY ROSTER ---")
        print("Players:", len(players), "/ 7")
        for player in sorted(players):
            print(" -", player)
        print("--------------------")

    def receive_loop(self):
        while self.running:
            try:
                data, address = self.sock.recvfrom(2048)
                msg = read_packet(data)

                if msg["session_id"] != self.lobby_id.hex():
                    continue

                if msg["sender_id"] != 0xFFFF:
                    continue

                msg_type = msg["message_type"]
                payload = msg["payload"]

                if self.verbose:
                    print("\n[RECEIVED]", hex(msg_type), payload)

                peer_id = payload.get("lobby_peer_id")

                if peer_id == self.lobby_peer_id:
                    continue

                if msg_type == 0x01:
                    if not isinstance(peer_id, str):
                        continue

                    name = payload.get("display_name")
                    host = payload.get("host")
                    port = payload.get("port")

                    if not isinstance(name, str):
                        continue
                    if not isinstance(host, str):
                        continue
                    if not isinstance(port, int):
                        continue
                    if not 1 <= port <= 65535:
                        continue

                    with self.lock:
                        is_new = peer_id not in self.roster

                        self.roster[peer_id] = {
                            "name": name,
                            "host": host,
                            "port": port,
                            "last_seen": time.monotonic()
                        }

                    if is_new:
                        print("\n[JOINED]", name)
                        self.show_roster()

                elif msg_type == 0x02:
                    with self.lock:
                        removed = self.roster.pop(peer_id, None)

                    if removed:
                        print("\n[LEFT]", removed["name"])
                        self.show_roster()

            except socket.timeout:
                continue

            except (ValueError, KeyError) as error:
                print("[INVALID PACKET]", error)

            except OSError:
                break

    def announce_loop(self):
        while self.running:
            payload = {
                "lobby_peer_id": self.lobby_peer_id,
                "display_name": self.name,
                "host": "127.0.0.1",
                "port": self.game_port
            }

            try:
                self.send_lobby(0x01, payload)
            except OSError as error:
                print("[BROADCAST ERROR]", error)

            now = time.monotonic()
            changed = False

            with self.lock:
                for peer_id in list(self.roster):
                    if peer_id == self.lobby_peer_id:
                        continue

                    if now - self.roster[peer_id]["last_seen"] > STALE_TIMEOUT:
                        del self.roster[peer_id]
                        changed = True

            if changed:
                print("\n[ROSTER] Removed stale peer.")
                self.show_roster()

            time.sleep(ANNOUNCE_INTERVAL)

    def start(self):
        print("7WD Lobby started!")
        print("Player:", self.name)
        print("Room:", self.room)
        print("Lobby Port:", LOBBY_PORT)
        print("Game Port:", self.game_port)

        self.show_roster()

        threading.Thread(
            target=self.receive_loop,
            daemon=True
        ).start()

        threading.Thread(
            target=self.announce_loop,
            daemon=True
        ).start()

        while self.running:
            command = input("\nType 'quit' to leave: ").strip().lower()

            if command == "quit":
                self.send_lobby(
                    0x02,
                    {"lobby_peer_id": self.lobby_peer_id}
                )
                self.running = False
                self.sock.close()
                self.game_socket.close()
                break


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--room", required=True)
    parser.add_argument("--verbose", action="store_true")

    args = parser.parse_args()

    lobby = LobbyPeer(args.name, args.room, args.verbose)
    lobby.start()
