"""Focused tests of pre-deal RING_CONFIRM failure handling (Python 3.9+)."""
import os, sys, time, unittest
from collections import deque
from unittest.mock import Mock
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
from lobby_seed import SeedLobbyPeer, RING_CONFIRM, ERROR

class RingAbortTests(unittest.TestCase):
    def make_peer(self):
        p = object.__new__(SeedLobbyPeer)
        p.my_id = 1
        p.lobby_id = b'0' * 16
        p.verbose = False
        p.name = 'Alice'
        p.join_aborted = False
        p.running = True
        p.aborted = False
        p.handshake_ready = True
        p.failed_ceremony = False
        p.seed_phase = 'CONFIRMING'
        p.disconnected_peers = set()
        p.recovery_phase = None
        p.seat_of = {1: 0, 2: 1, 3: 2}
        p.ring_abort_reason = None
        p.ring_abort_disconnect_reason = None
        p.ring_abort_started_at = None
        p.ring_abort_offender_id = None
        p.game_sock = Mock()
        p.send_next = Mock() # leave messages queued to test the grace period
        p.log = Mock()
        p.barrier_started = time.monotonic() - 11
        p.commits = {1:'a',2:'b',3:'c'}
        p.reveals = {1:b'a',2:b'b',3:b'c'}
        p.ring_confirms = {1:{'seat': 0},2:{'seat':1}}
        p.channels = {
            pid: {'failed': False,'pending': {'type': RING_CONFIRM},
                  'queue': deque(), 'address':('127.0.0.1',6000+pid),
                  'name': 'P%d'%pid}
            for pid in (2,3)
        }
        return p

    def test_mismatch_sends_reliable_error_before_abort(self):
        p = self.make_peer()
        p.report_invalid(3, 'Ring/Wonder confirmation mismatch')
        self.assertTrue(p.failed_ceremony)
        self.assertEqual(p.seed_phase,'ABORTING')
        self.assertTrue(p.running, 'socket must remain open for reliable error')
        self.assertEqual(p.ring_abort_offender_id,3)
        for ch in p.channels.values():
            errors = [payload for typ,payload in ch['queue'] if typ == ERROR]
            self.assertEqual(len(errors),1)
            self.assertEqual(errors[0]['code'],'RING_MISMATCH')
        p.check_ring_abort_progress()
        self.assertFalse(p.join_aborted,'do not abort before errors are delivered')
        # Model reliable ACK processing by removing the queued ERRORs.
        for ch in p.channels.values():
            ch['queue'].clear()
        p.check_ring_abort_progress()
        self.assertTrue(p.join_aborted)
        self.assertFalse(p.running)
        # Both notification packets are pre-game DISCONNECTs about peer 3.
        from packet import read_packet
        self.assertTrue(p.game_sock.sendto.called)
        for call in p.game_sock.sendto.call_args_list:
            payload=read_packet(call.args[0])['payload']
            self.assertEqual(payload['reason'],'PROTOCOL_VIOLATION')
            self.assertEqual(payload['peer_id'],3)

    def test_ring_timeout_sends_error_timeout_then_aborts(self):
        p = self.make_peer()
        # Peer 3 missing RING_CONFIRM, rather than mismatching it.
        p.check_seed_progress()
        self.assertTrue(p.running)
        self.assertEqual(p.seed_phase,'ABORTING')
        self.assertEqual(p.ring_abort_offender_id,3)
        for ch in p.channels.values():
            errors=[payload for typ,payload in ch['queue'] if typ == ERROR]
            self.assertEqual(len(errors),1)
            self.assertEqual(errors[0]['code'],'TIMEOUT')

if __name__=='__main__':
    unittest.main(verbosity=2)
