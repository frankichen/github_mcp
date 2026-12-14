#!/usr/bin/env python3
"""Infrastructure-only real two-Nginx integration. No production service, database,
account or gateway is touched. Two loopback upstreams emit a slot-specific test
response; this verifies routing/reload mechanics, not business API acceptance.
"""
import contextlib
import http.server
import os
import pathlib
import socket
import subprocess
import tempfile
import threading
import time
import sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/'sxt_production_release'))
import dual_gateway_node as n


def run(args,timeout=30):
    p=subprocess.run(args,capture_output=True,timeout=timeout);assert p.returncode==0, args[0]+':'+str(p.returncode);return p.stdout

def port():
    with socket.socket() as s:s.bind(('127.0.0.1',0));return s.getsockname()[1]

def serve(slot):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def do_GET(self):
            self.send_response(200);self.end_headers();self.wfile.write(slot.encode())
    s=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler);threading.Thread(target=s.serve_forever,daemon=True).start();return s

with tempfile.TemporaryDirectory(prefix='lenshub-dual-nginx-qa-') as td:
    r=pathlib.Path(td);router=r/'router';router.mkdir();active=router/'active.conf';blue=serve('blue');green=serve('green');n.PORTS={'blue':(blue.server_address[1],blue.server_address[1]),'green':(green.server_address[1],green.server_address[1])};active.write_bytes(n.route_bytes('blue'));os.chmod(active,0o644)
    pub,priv=port(),port();assert pub!=priv
    run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=127.0.0.1','-addext','subjectAltName=IP:127.0.0.1','-keyout',str(r/'qa.key'),'-out',str(r/'qa.crt')]);
    names=[f'lenshub-release-dualqa-{os.getpid()}-public',f'lenshub-release-dualqa-{os.getpid()}-private'];n.GATEWAYS=tuple(names);started=[]
    try:
        for name,listen,tls in [(names[0],pub,False),(names[1],priv,True)]:
            conf=r/(name+'.conf');conf.write_text('worker_processes 1; events { worker_connections 128; } http { access_log off; server { listen 127.0.0.1:'+str(listen)+(' ssl' if tls else '')+'; '+('ssl_certificate /qa/qa.crt; ssl_certificate_key /qa/qa.key; ' if tls else '')+'include /etc/nginx/lenshub-router/active.conf; location / { proxy_pass $lenshub_api; add_header X-LensHub-Release-Slot $lenshub_slot; } } }')
            run(['docker','run','--rm','-d','--name',name,'--network','host','--entrypoint','nginx','-v',str(conf)+':/etc/nginx/nginx.conf:ro','-v',str(router)+':/etc/nginx/lenshub-router:ro','-v',str(r)+':/qa:ro','nginx:1.31.9-alpine','-g','daemon off;']);started.append(name)
        def verify(slot):
            try:return run(['curl','--noproxy','*','--fail','-sS','--max-time','2',f'http://127.0.0.1:{pub}/']).decode()==slot and run(['curl','--noproxy','*','--fail','-sS','--max-time','2','--cacert',str(r/'qa.crt'),f'https://127.0.0.1:{priv}/']).decode()==slot
            except (AssertionError,subprocess.TimeoutExpired):return False
        assert n.wait_until(lambda:verify('blue'),15),'initial real gateway health failed'
        n.switch_pair(active,active.read_bytes(),'green',n.test_both,n.reload_both,verify);assert verify('green');print('REAL_PUBLIC_PRIVATE_RELOAD_AND_ROUTE_PASS',flush=True)
        n.switch_pair(active,active.read_bytes(),'blue',n.test_both,n.reload_both,verify);assert verify('blue');print('REAL_GREEN_TO_BLUE_PASS',flush=True)
        first=[True]
        def fail_second_reload():
            if first[0]:
                first[0]=False;run(['docker','exec',names[0],'nginx','-s','reload']);raise RuntimeError('injected partial reload failure')
            n.reload_both()
        try:n.switch_pair(active,active.read_bytes(),'green',n.test_both,fail_second_reload,verify)
        except RuntimeError as e:assert str(e)=='INCOMPLETE_SWITCH_RESTORED',str(e)
        else:raise AssertionError('partial reload did not fail')
        assert verify('blue') and n.parse_route(active.read_bytes())=='blue';print('REAL_PARTIAL_RELOAD_COMPENSATION_PASS',flush=True)
        def reject():raise RuntimeError('injected syntax failure')
        try:n.switch_pair(active,active.read_bytes(),'green',reject,n.reload_both,verify)
        except RuntimeError:pass
        else:raise AssertionError('syntax failure not propagated')
        assert verify('blue') and n.parse_route(active.read_bytes())=='blue';print('REAL_NO_RELOAD_ON_CONFIG_REJECTION_PASS',flush=True)
    finally:
        for name in started:subprocess.run(['docker','stop','--time','2',name],capture_output=True,timeout=15)
        blue.shutdown();green.shutdown()
