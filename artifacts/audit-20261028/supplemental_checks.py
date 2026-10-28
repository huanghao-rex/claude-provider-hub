#!/usr/bin/env python3
"""Additional local, isolated failure checks; no provider traffic."""
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

sys.dont_write_bytecode=True
HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module
b=load('bridge_fixture',ROOT/'bridge.py')
t=load('suite_fixture',ROOT/'test_hub.py')
results=[]
def save(name,**data):
    item={'check':name,**data};results.append(item);print(json.dumps(item),flush=True)
with tempfile.TemporaryDirectory(prefix='clhub-audit-extra-') as tmp:
    home=Path(tmp);env={'HOME':tmp,'PATH':'/usr/bin:/bin:/usr/sbin:/sbin','PYTHONDONTWRITEBYTECODE':'1'}
    fake=home/'fail-agy';fake.write_text('#!/bin/sh\nexit 42\n');fake.chmod(0o700)
    class Quiet(b.ClagyHandler):
        def log_message(self,*args): pass
    server=b.ThreadedHTTPServer(('127.0.0.1',0),Quiet)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with mock.patch.object(b,'AGY_BIN',str(fake)),mock.patch.object(t,'BASE_URL',f'http://127.0.0.1:{server.server_port}'):
            t.test_stream_message()
            save('S01_suite_false_positive',fake_agy_exit=42,original_test_stream_message='PASS',expected_marker_checked=False)
    finally:
        server.shutdown();server.server_close();thread.join()
    sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen()
    port=sock.getsockname()[1]
    r=subprocess.run([sys.executable,str(ROOT/'bridge.py'),'--status','--port',str(port)],env=env,text=True,capture_output=True)
    save('S02_port_only_health',listener='bare TCP socket, not bridge',returncode=r.returncode,stdout=r.stdout,profile_mode=oct((home/'.claude-agy').stat().st_mode & 0o777))
    sock.close()
    processes=[]
    try:
        for _ in range(2):
            sock=socket.socket();sock.bind(('127.0.0.1',0));port=sock.getsockname()[1];sock.close()
            p=subprocess.Popen([sys.executable,str(ROOT/'bridge.py'),'--port',str(port)],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
            processes.append((p,port))
            for _ in range(50):
                try:
                    with socket.create_connection(('127.0.0.1',port),timeout=0.1):break
                except OSError:time.sleep(0.02)
            else:raise RuntimeError('fixture daemon failed to bind')
        pid_file=home/'.claude-agy/clagy.pid';stored_pid=int(pid_file.read_text())
        r=subprocess.run([sys.executable,str(ROOT/'bridge.py'),'--stop','--port',str(processes[0][1])],env=env,text=True,capture_output=True)
        processes[1][0].wait(timeout=3)
        save('S03_shared_pid_stops_wrong_port',first_pid=processes[0][0].pid,second_pid=processes[1][0].pid,stored_pid=stored_pid,requested_stop_port=processes[0][1],first_still_running=processes[0][0].poll() is None,second_returncode=processes[1][0].poll(),stdout=r.stdout)
    finally:
        for p,_ in processes:
            if p.poll() is None:os.killpg(p.pid,signal.SIGTERM);p.wait(timeout=3)
    r=subprocess.run(['git','-c','core.excludesFile=/dev/null','check-ignore','--no-index','-v','.env.production'],cwd=ROOT,capture_output=True,text=True)
    save('S04_portable_gitignore',path='.env.production',global_ignore_disabled=True,returncode=r.returncode,stdout=r.stdout)
(HERE/'supplemental-results.json').write_text(json.dumps(results,indent=2))
