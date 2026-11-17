
import argparse
import socket
import threading
import time
from collections import deque

from packet import create_packet, read_packet, create_session_id

RTO_INIT = 0.2
RTO_MAX = 3.2
RETRY_MAX = 6


class UDPPeer:
    def __init__(self, port, peer_port, peer_id, verbose):
        self.port = port
        self.peer_port = peer_port
        self.peer_id = peer_id
        self.verbose = verbose
        self.session_id = create_session_id("test-room")

        self.next_seq = 1
        self.expected_seq = 1

        self.pending = None
        self.waiting = deque()
        self.lock = threading.Lock()

        self.channel_failed = False
        self.drop_next_ack = False
        self.running = True

        self.sock = socket.socket(
            socket.AF_INET, socket.SOCK_DGRAM
        )
        self.sock.bind(("127.0.0.1", port))
        self.sock.settimeout(0.1)

    def send_packet(self, msg_type, payload, seq=0,
                    ack=0, flags=0):
        packet = create_packet(
            message_type=msg_type,
            payload=payload,
            session_id=self.session_id,
            sender_id=self.peer_id,
            sequence_number=seq,
            ack_number=ack,
            flags=flags
        )

        self.sock.sendto(
            packet, ("127.0.0.1", self.peer_port)
        )

        if self.verbose:
            print(
                "\n[SENT]",
                "Type:", hex(msg_type),
                "| Seq:", seq,
                "| Ack:", ack,
                "| Flags:", hex(flags),
                "| Payload:", payload
            )

    def send_reliable(self, msg_type, payload):
        with self.lock:
            if self.channel_failed:
                print("Channel failed. Cannot send.")
                return

            if self.pending is not None:
                self.waiting.append((msg_type, payload))
                print("Message queued until ACK arrives.")
                return

            seq = self.next_seq
            self.next_seq += 1

            self.pending = {
                "type": msg_type,
                "payload": payload,
                "seq": seq,
                "rto": RTO_INIT,
                "deadline": time.monotonic() + RTO_INIT,
                "timeouts": 0
            }

        self.send_packet(msg_type, payload, seq=seq)

    def send_ack(self, msg_type, ack_seq):
        if self.drop_next_ack:
            self.drop_next_ack = False
            print("\n[TEST] Deliberately dropped one ACK!")
            return

        self.send_packet(
            msg_type,
            None,
            seq=0,
            ack=ack_seq,
            flags=0x01
        )

    def handle_ack(self, ack_seq):
        next_message = None

        with self.lock:
            if (self.pending is None or
                    ack_seq != self.pending["seq"]):
                return

            print("\n[ACK CONFIRMED] Seq:", ack_seq)
            self.pending = None

            if self.waiting:
                next_message = self.waiting.popleft()

        if next_message:
            self.send_reliable(*next_message)

    def retransmission_loop(self):
        while self.running:
            time.sleep(0.02)

            resend = None

            with self.lock:
                p = self.pending

                if p is None:
                    continue

                if time.monotonic() < p["deadline"]:
                    continue

                p["timeouts"] += 1

                if p["timeouts"] >= RETRY_MAX:
                    print("\n[CHANNEL FAILED] Retry limit reached.")
                    self.channel_failed = True
                    self.pending = None
                    self.waiting.clear()
                    continue

                p["rto"] = min(p["rto"] * 2, RTO_MAX)
                p["deadline"] = time.monotonic() + p["rto"]

                resend = (
                    p["type"], p["payload"],
                    p["seq"], p["timeouts"]
                )

            if resend:
                msg_type, payload, seq, attempt = resend

                print(
                    "\n[RETRANSMITTING]",
                    "Seq:", seq,
                    "| Attempt:", attempt
                )

                self.send_packet(
                    msg_type, payload,
                    seq=seq, flags=0x02
                )

    def receive_messages(self):
        while self.running:
            try:
                data, address = self.sock.recvfrom(2048)

                if address != ("127.0.0.1", self.peer_port):
                    continue

                msg = read_packet(data)

                if msg["session_id"] != self.session_id.hex():
                    continue

                msg_type = msg["message_type"]
                seq = msg["sequence_number"]
                flags = msg["flags"]

                if self.verbose:
                    print(
                        "\n[RECEIVED]",
                        "Type:", hex(msg_type),
                        "| Seq:", seq,
                        "| Ack:", msg["ack_number"],
                        "| Flags:", hex(flags),
                        "| Payload:", msg["payload"]
                    )

                # Bare ACK
                if flags & 0x01 and seq == 0:
                    self.handle_ack(msg["ack_number"])
                    continue

                # PING/PONG are not retransmitted or ACKed
                if msg_type == 0x15:
                    self.send_packet(
                        0x16,
                        {"echo_sent_at_ms":
                         msg["payload"]["sent_at_ms"]}
                    )
                    continue

                if msg_type == 0x16:
                    now = time.monotonic_ns() // 1_000_000
                    rtt = now - msg["payload"]["echo_sent_at_ms"]
                    print("\nPONG received! RTT:", rtt, "ms")
                    continue

                # Reliable-message duplicate detection
                if seq < self.expected_seq:
                    print("\n[DUPLICATE] Seq:", seq)
                    self.send_ack(msg_type, self.expected_seq - 1)
                    continue

                if seq > self.expected_seq:
                    print("\n[OUT OF ORDER] Seq:", seq)
                    self.send_ack(msg_type, self.expected_seq - 1)
                    continue

                self.expected_seq += 1
                self.send_ack(msg_type, self.expected_seq - 1)

                if msg_type == 0x05:
                    print("\nHELLO processed.")
                    self.send_reliable(0x06, {})

                elif msg_type == 0x06:
                    print("\nHELLO_ACK received!")

            except socket.timeout:
                continue

            except (ValueError, KeyError, TypeError) as error:
                print("\nInvalid packet:", error)

            except OSError:
                break

    def start(self):
        print("UDP Peer started!")
        print("My port:", self.port)
        print("Other peer port:", self.peer_port)

        threading.Thread(
            target=self.receive_messages,
            daemon=True
        ).start()

        threading.Thread(
            target=self.retransmission_loop,
            daemon=True
        ).start()

        while self.running:
            command = input(
                "\nCommand (hello/ping/dropack/quit): "
            ).strip().lower()

            if command == "hello":
                self.send_reliable(0x05, {})

            elif command == "ping":
                timestamp = time.monotonic_ns() // 1_000_000
                self.send_packet(
                    0x15, {"sent_at_ms": timestamp}
                )

            elif command == "dropack":
                self.drop_next_ack = True
                print("Next outgoing ACK will be dropped.")

            elif command == "quit":
                self.running = False
                self.sock.close()
                break

            else:
                print("Unknown command.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--peer-port", type=int, required=True)
    parser.add_argument("--peer-id", type=int, required=True)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    peer = UDPPeer(
        args.port, args.peer_port,
        args.peer_id, args.verbose
    )
    peer.start()
