"""Three healthy real local UDP peer sockets (normal setup baseline)."""
import os
import sys
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import time
import threading
from collections import deque
from lobby_seed import SeedLobbyPeer

class Demo(SeedLobbyPeer):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.done=False
    def print_final_setup(self):
        self.done=True
        print('[TEST COMPLETE]',self.my_id,self.ring,self.seed_bytes.hex()[:8])

peers=[Demo('Alice','real-udp-recovery',False),Demo('Bob','real-udp-recovery',False),Demo('Charlie','real-udp-recovery',False)]
ports={i:p.game_port for i,p in enumerate(peers,1)}

for i,p in enumerate(peers,1):
    p.my_id=i
    p.handshake_started_at=time.monotonic()
    p.handshake_started=True
    p.channels={j: {'address':('127.0.0.1', port),'name': 'P'+str(j),
         'next_seq':1,'expected_seq':1,'pending':None,'queue':deque(),
         'hello_received':False,'hello_ack_received':False,
         'hello_transport_acked':False,'hello_ack_transport_acked':False,
         'failed':False}
         for j,port in ports.items() if j!=i}
    threading.Thread(target=p.game_loop,daemon=True).start()
start=time.monotonic()
while time.monotonic()-start<22 and not all(p.done for p in peers) and not any(p.join_aborted for p in peers):
    time.sleep(0.1)
for p in peers:
    print('STATUS',p.my_id,p.handshake_ready,p.seed_phase,p.live_peer_ids(), p.membership_votes,p.membership_ready, p.join_aborted)
assert all(p.done for p in peers), 'some peers failed to complete seed ceremony'
assert all(p.live_peer_ids()=={1,2,3} for p in peers)
assert len({p.seed_bytes for p in peers})==1
assert len({tuple(p.ring) for p in peers})==1
print('PASS: three healthy real UDP peers completed seed and matched ring')
# Focused reliable UDP transport test for corrected SCORE_REPORT.
from rules_protocol import SCORE_REPORT

received = {2: [], 3: []}

# Register a transport-level handler on both receiving peers.
for seat in (2, 3):
    peers[seat - 1].message_handlers[SCORE_REPORT] = (
        lambda sender, payload, s=seat:
            received[s].append((sender, payload))
    )

sender = peers[0]  # Alice, peer ID 1

# Record the next sequence numbers before sending.
before = {
    seat: sender.channels[seat]["next_seq"]
    for seat in (2, 3)
}

first = {"test_revision": 1}
corrected = {"test_revision": 2}

# Send two messages of the same type through the reliable queue.
sender.broadcast_reliable(SCORE_REPORT, first)
sender.broadcast_reliable(SCORE_REPORT, corrected)

# Allow the real UDP receive/ACK loops to process both.
deadline = time.monotonic() + 10
while time.monotonic() < deadline:
    if all(len(received[seat]) >= 2 for seat in (2, 3)):
        break
    time.sleep(0.05)

for seat in (2, 3):
    assert received[seat] == [
        (1, first),
        (1, corrected),
    ], f"Peer {seat} did not receive both reports correctly: {received[seat]}"

    assert sender.channels[seat]["next_seq"] == before[seat] + 2, (
        f"Peer {seat}: sequence counter did not advance twice"
    )

print("PASS: both SCORE_REPORT messages delivered in order with distinct sequence numbers")

# Replay the first packet with its original sequence number.
# Receiver should ACK it but must not deliver it again.
sender.transmit(2, SCORE_REPORT, first, before[2])
time.sleep(0.5)

assert len(received[2]) == 2, (
    f"Duplicate packet was delivered again: {received[2]}"
)

print("PASS: duplicate SCORE_REPORT ignored by receiver")
for p in peers:
    p.running=False
    try: p.game_sock.close();p.sock.close();p.tx_sock.close()
    except OSError:pass
