"""Small focused tests. Run: python3 recovery_tests/test_recovery_units.py"""
import os
import sys
import unittest
from collections import deque
from unittest.mock import Mock
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from lobby_hello import HelloLobbyPeer, parse_pregame_disconnect

class RecoveryTests(unittest.TestCase):
    def test_malformed_membership_rejected(self):
        with self.assertRaises(ValueError):
            parse_pregame_disconnect({
                'reason':'TIMEOUT', 'peer_id':4, 'phase':'HELLO',
                'membership':[1, 2, []], 'recovery_round':1
            }, {1,2,3,4})

    def test_quorum_lost_aborts_without_starting_seed(self):
        peer=object.__new__(HelloLobbyPeer)
        peer.my_id=1
        peer.channels={2:{'failed':False,'pending':None,'queue':deque()},
                       3:{'failed':False,'pending':None,'queue':deque()}}
        peer.disconnected_peers=set()
        peer.join_aborted=False
        peer.join_timed_out=False
        peer.handshake_ready=False
        peer.running=True
        peer.recovery_phase=None
        peer.transmit=Mock()
        result=peer.begin_membership_recovery('HELLO', {3})
        self.assertFalse(result)
        self.assertTrue(peer.join_aborted)
        self.assertFalse(peer.running)
        self.assertFalse(peer.handshake_ready)
        self.assertTrue(any(c.args[2]['reason']=='QUORUM_LOST' for c in peer.transmit.call_args_list))

if __name__=='__main__': unittest.main(verbosity=2)
