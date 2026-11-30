"""Three real UDP peers; fourth sends an invalid SEED_REVEAL."""
import threading
import os
import sys
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import time
from collections import deque
from lobby_seed import SeedLobbyPeer, sha256
import socket
from packet import create_packet

class Demo(SeedLobbyPeer):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.done=False
    def print_final_setup(self):
        self.done=True
        print('[TEST COMPLETE]',self.my_id,self.ring,self.seed_bytes.hex()[:8])

peers=[Demo('Alice','real-udp-seed-recovery',False),Demo('Bob','real-udp-seed-recovery',False),Demo('Charlie','real-udp-seed-recovery',False)]
ports={i:p.game_port for i,p in enumerate(peers,1)}
ghost=socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
ghost.bind(("127.0.0.1", 0))
ports[4]=ghost.getsockname()[1]
for i,p in enumerate(peers,1):
    p.my_id=i
    p.handshake_started=True
    p.handshake_ready=True
    p.handshake_started_at=time.monotonic()
    p.channels={j: {'address':('127.0.0.1',port),'name':'P'+str(j),
        'next_seq':3,'expected_seq':3,'pending':None,'queue':deque(),
        'hello_received':True,'hello_ack_received':True,
        'hello_transport_acked':True,'hello_ack_transport_acked':True,'failed':False}
        for j,port in ports.items() if j!=i}
    # network loop's startup HELLO must be bypassed in this isolated seed test.
    def loop(peer):
        peer.game_sock.settimeout(.05)
        while peer.running:
            try:
                d,addr=peer.game_sock.recvfrom(2048)
                from packet import read_packet
                pkt=read_packet(d)
                ch=peer.channels.get(pkt['sender_id'])
                if pkt['message_type']==0x17 and pkt['sequence_number']==0 and not peer.seed_finished and ch and ch['address']==addr:
                    peer.on_pregame_disconnect(pkt['sender_id'],pkt['payload'])
                else:
                    peer.handle_message(pkt,addr)
            except __import__('socket').timeout:
                pass
            peer.retry_timed_out()
            peer.check_handshake_ready()
    threading.Thread(target=loop,args=(p,),daemon=True).start()
# The ghost transmits its valid commitment once and disappears before revealing.
nonce = b"x" * 32
pkt = create_packet(0x07, {"commitment": sha256(nonce).hex()}, peers[0].lobby_id, 4,
                    sequence_number=3)
for pid, peer in enumerate(peers,1):
    ghost.sendto(pkt,("127.0.0.1",peer.game_port))
# Deliberately reveal a nonce that does not match the ghost's commitment.
# This is a locally verifiable protocol violation.
time.sleep(.3)
bad = create_packet(0x08, {"nonce": (b"y" * 32).hex()}, peers[0].lobby_id, 4,
                    sequence_number=4)
for peer in peers:
    ghost.sendto(bad,("127.0.0.1",peer.game_port))
start=time.monotonic()
while time.monotonic()-start<23 and not all(p.done for p in peers) and not any(p.join_aborted for p in peers):
    time.sleep(.1)
for p in peers:
    print('STATUS',p.my_id,p.seed_phase,p.live_peer_ids(), p.join_aborted)
assert all(p.done for p in peers), 'some peers failed to complete seed reveal recovery'
assert all(p.live_peer_ids()=={1,2,3} for p in peers)
assert len({p.seed_bytes for p in peers})==1
assert len({tuple(p.ring) for p in peers})==1
print('PASS: three real UDP peers recovered from fourth commitment mismatch')
ghost.close()
for p in peers:
    p.running=False
    try:p.game_sock.close();p.sock.close();p.tx_sock.close()
    except OSError:pass
