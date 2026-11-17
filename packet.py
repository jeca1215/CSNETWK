
import hashlib
import json
import struct

# RFC 7WD-1: Fixed 32-byte packet header
HEADER_FORMAT = "!BBBB16sHHII"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)

MAX_PACKET_SIZE = 1200
PROTOCOL_VERSION = 1


def create_session_id(room_code):
    """Create a 16-byte session ID from the room code."""
    return hashlib.sha256(
        room_code.encode("utf-8")
    ).digest()[:16]


def create_packet(message_type, payload, session_id,
                  sender_id, sequence_number=1,
                  ack_number=0, flags=0):
    """Convert a message into a 7WD UDP packet."""

    
    if payload is None:
        if not (flags & 0x01):
            raise ValueError("Only ACK packets may have an empty payload")
        payload_bytes = b""
    else:
        payload_bytes = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False
        ).encode("utf-8")


    if len(session_id) != 16:
        raise ValueError("Session ID must be 16 bytes")

    header = struct.pack(
        HEADER_FORMAT,
        PROTOCOL_VERSION,
        message_type,
        flags,
        0,                 # Reserved byte
        session_id,
        sender_id,
        len(payload_bytes),
        sequence_number,
        ack_number
    )

    packet = header + payload_bytes

    if len(packet) > MAX_PACKET_SIZE:
        raise ValueError("Packet exceeds 1200 bytes")

    return packet


def read_packet(packet):
    """Decode a received 7WD UDP packet."""

    if len(packet) < HEADER_SIZE:
        raise ValueError("Packet is too short")

    if len(packet) > MAX_PACKET_SIZE:
        raise ValueError("Packet exceeds 1200 bytes")

    header = packet[:HEADER_SIZE]

    (version, message_type, flags, reserved,
     session_id, sender_id, payload_length,
     sequence_number, ack_number) = struct.unpack(
        HEADER_FORMAT, header
    )

    if version != PROTOCOL_VERSION:
        raise ValueError("Unsupported protocol version")

    if len(packet) != HEADER_SIZE + payload_length:
        raise ValueError("Invalid payload length")

    payload_bytes = packet[HEADER_SIZE:]

    
    if payload_length == 0:
        if not (flags & 0x01):
            raise ValueError("Unexpected empty payload")
        payload = {}
    else:
        payload = json.loads(payload_bytes.decode("utf-8"))

    if not isinstance(payload, dict):
        raise ValueError("Payload must be a JSON object")

    return {
        "version": version,
        "message_type": message_type,
        "flags": flags,
        "session_id": session_id.hex(),
        "sender_id": sender_id,
        "sequence_number": sequence_number,
        "ack_number": ack_number,
        "payload": payload
    }


# Test our packet functions
if __name__ == "__main__":

    print("Testing 7WD Packet Format...")

    session_id = create_session_id("cs-netwk-w3")

    test_payload = {
        "lobby_peer_id": "a" * 32,
        "display_name": "Test Player",
        "host": "127.0.0.1",
        "port": 5000
    }

    packet = create_packet(
        message_type=0x01,
        payload=test_payload,
        session_id=session_id,
        sender_id=0xFFFF
    )

    result = read_packet(packet)

    print("Header size:", HEADER_SIZE, "bytes")
    print("Packet created successfully!")
    print("Message type:", hex(result["message_type"]))
    print("Sender ID:", hex(result["sender_id"]))
    print("Decoded payload:", result["payload"])
    print("Packet test PASSED!")
        # Test a bare acknowledgment packet
    ack_packet = create_packet(
        message_type=0x05,
        payload=None,
        session_id=session_id,
        sender_id=2,
        sequence_number=0,
        ack_number=1,
        flags=0x01
    )

    decoded_ack = read_packet(ack_packet)

    assert len(ack_packet) == 32
    assert decoded_ack["flags"] & 0x01
    assert decoded_ack["ack_number"] == 1

    print("Bare ACK packet test PASSED!")
