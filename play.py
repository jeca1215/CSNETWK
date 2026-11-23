"""Run a full 7WD peer with Member 3's rules (trading, effects, military, scoring).
Member 3

Same options as draft_peer.py. It only subclasses Member 2's DraftPeer, so none of
their files are edited:
    python play.py --name Alice --room cs-netwk-w3 [--auto] [--verbose] [--both-sides]

Two small things the subclass fixes (they cannot be done from inside the rules module):
  * the engine stops ticking once the draft is COMPLETE, but SCORE_REPORT/GAME_END
    still need a clock, so we call rules.tick() every loop;
  * --auto peers must wait for GAME_END, not for the draft to finish, or they would
    leave the room before scoring is agreed.
"""

import argparse
import time

from draft_engine import COMPLETE
from draft_peer import DraftPeer, say
from member3_rules import Member3Rules


class Member3Peer(DraftPeer):
    def check_handshake_ready(self):
        super().check_handshake_ready()
        if self.engine is not None:
            self.rules.tick()

    def _auto_wait(self):
        done_at = None
        while self.running and not self.rules.game_over:
            if self.engine is not None and self.engine.state == COMPLETE:
                done_at = done_at or time.monotonic()
                if time.monotonic() - done_at > 60:          # scoring never agreed
                    say("[MEMBER 3] Gave up waiting for GAME_END (see violations above).")
                    break
            time.sleep(0.2)
        deadline = time.monotonic() + 10                     # let our last messages get ACKed
        while self.running and time.monotonic() < deadline and not self.channels_idle():
            time.sleep(0.1)
        time.sleep(1.0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--room", required=True)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--both-sides", action="store_true")
    parser.add_argument("--auto", action="store_true",
                        help="pick the first legal option automatically (testing)")
    args = parser.parse_args()
    Member3Peer(args.name, args.room, args.verbose, args.both_sides, args.auto,
                rules=Member3Rules()).start()
