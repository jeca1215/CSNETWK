"""Member 4 - Lennard: tests for chat.py.

    python -m unittest test_chat
"""

import unittest

from chat import (DIRECT_MESSAGE, GROUP_MESSAGE, MAX_TEXT_BYTES, format_chat, make_chat,
                  parse_chat, parse_chat_command)


class ChatTests(unittest.TestCase):
    def test_payload_round_trip(self):
        self.assertEqual(parse_chat(make_chat("hello")), "hello")

    def test_limit_is_bytes_not_characters(self):
        make_chat("a" * MAX_TEXT_BYTES)
        with self.assertRaises(ValueError):
            make_chat("a" * (MAX_TEXT_BYTES + 1))
        with self.assertRaises(ValueError):
            make_chat("é" * 501)          # 1002 bytes in UTF-8

    def test_bad_payloads(self):
        for bad in ({}, {"text": 5}, {"text": "   "}, "hello", None):
            with self.assertRaises(ValueError):
                parse_chat(bad)

    def test_commands_keep_case(self):
        self.assertEqual(parse_chat_command("gm Hello Everyone"), ("gm", None, "Hello Everyone"))
        self.assertEqual(parse_chat_command("DM 2  Nice Move"), ("dm", "2", "Nice Move"))
        self.assertEqual(parse_chat_command("dm Bob"), ("dm", "Bob", ""))
        self.assertIsNone(parse_chat_command("2 discard"))
        self.assertIsNone(parse_chat_command("gmail"))

    def test_format(self):
        self.assertIn("DM from Bob", format_chat(DIRECT_MESSAGE, "Bob", "hi"))
        self.assertIn("[ALL] Bob: hi", format_chat(GROUP_MESSAGE, "Bob", "hi"))


if __name__ == "__main__":
    unittest.main()
