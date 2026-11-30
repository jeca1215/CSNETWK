"""Three real UDP processes' worth of peer sockets with one ghost in the manifest.
Not a full gameplay test; exercises HELLO -> seed -> ring after ghost timeout.
"""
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
ports[4]=65000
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
print('PASS: three real UDP peers recovered from fourth HELLO failure and matched seed+ring')
for p in peers:
    p.running=False
    try: p.game_sock.close();p.sock.close();p.tx_sock.close()
    except OSError:pass
