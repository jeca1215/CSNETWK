"""Member 4 - Lennard: chat messages (RFC 7WD-1 Section 7.12).

DIRECT_MESSAGE (0x18) goes to exactly one peer, like HAND_PASS.
GROUP_MESSAGE  (0x19) goes to every other peer, like ACTION_ANNOUNCE.

Both use the normal reliable channels (Section 6), so they only work after
the HELLO handshake (Section 7.5) - there is no chat in the lobby.

Chat has NO game meaning (Section 7.12):
  - it never counts toward a barrier (not a CARD_COMMIT, not a HAND_PASS...)
  - it is never added to the Public Log
  - the game state code never looks at it
That is guaranteed by design here: chat messages are delivered only to the
functions in this file and to the screen. They are never passed to Member 2's
draft engine or Member 3's rules.
"""

DIRECT_MESSAGE = 0x18
GROUP_MESSAGE = 0x19
CHAT_TYPES = frozenset([DIRECT_MESSAGE, GROUP_MESSAGE])
MAX_TEXT_BYTES = 1000          # "<string, <= 1000 bytes UTF-8>" (RFC 8.3)


def check_text(text):
    """Return the text if it is a valid chat body, else raise ValueError."""
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    if not text.strip():
        raise ValueError("text is empty")
    size = len(text.encode("utf-8"))
    if size > MAX_TEXT_BYTES:
        raise ValueError("text is {} bytes; the limit is {} bytes of UTF-8".format(size, MAX_TEXT_BYTES))
    return text


def make_chat(text):
    """Payload for both DIRECT_MESSAGE and GROUP_MESSAGE: {"text": ...}."""
    return {"text": check_text(text)}


def parse_chat(payload):
    """Validate a received chat payload and return its text (or raise ValueError)."""
    if not isinstance(payload, dict) or "text" not in payload:
        raise ValueError("chat payload must be an object with a 'text' field")
    return check_text(payload["text"])


def format_chat(msg_type, sender_label, text):
    """How a received chat line is printed on screen."""
    if msg_type == DIRECT_MESSAGE:
        return "[CHAT][DM from {}] {}".format(sender_label, text)
    return "[CHAT][ALL] {}: {}".format(sender_label, text)


def parse_chat_command(line):
    """Turn a typed line into a chat request, or None if it isn't a chat command.

    'dm <seat or name> <text>' -> ("dm", target, text)
    'gm <text>'                -> ("gm", None, text)
    The text keeps its original upper/lower case.
    """
    stripped = line.strip()
    word = stripped.split(" ", 1)[0].lower()
    if word == "gm":
        parts = stripped.split(None, 1)
        return ("gm", None, parts[1] if len(parts) > 1 else "")
    if word == "dm":
        parts = stripped.split(None, 2)
        target = parts[1] if len(parts) > 1 else ""
        return ("dm", target, parts[2] if len(parts) > 2 else "")
    return None
