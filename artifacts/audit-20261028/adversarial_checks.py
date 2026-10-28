#!/usr/bin/env python3
"""Independent local fixtures. No real credentials or provider requests."""
import contextlib
import datetime
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("audited_bridge", ROOT / "bridge.py")
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)
results = []

def record(name, observed, defect):
    item = dict(check=name, defect_reproduced=bool(defect), observed=observed)
    results.append(item)
    print(json.dumps(item, ensure_ascii=False), flush=True)

class QuietHandler(b.ClagyHandler):
    def log_message(self, *args):
        pass

def post(server, path, body, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
    raw = json.dumps(body).encode()
    c.request("POST", path, raw, {"Content-Type": "text/plain", **(headers or {})})
    r = c.getresponse()
    data = r.read().decode()
    status = r.status
    c.close()
    return status, data

def events(data):
    return [json.loads(line[6:]) for line in data.splitlines() if line.startswith("data: ")]

class Upstream(io.BytesIO):
    pass

with tempfile.TemporaryDirectory(prefix="clhub-audit-") as tmp:
    home = Path(tmp)
    env = {"HOME": tmp, "PATH": str(home/".local/bin")+":/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONDONTWRITEBYTECODE": "1"}
    stub = home / "fake_agy.py"
    stub.write_text("#!/usr/bin/python3\nimport os,sys,json,time,pathlib\np=pathlib.Path(__file__).parent\np.joinpath('spawn.json').write_text(json.dumps({'argv':sys.argv,'cwd':os.getcwd()}))\nprompt=sys.stdin.read()\nif 'FAIL_FIXTURE' in prompt: sys.exit(42)\nprint(json.dumps({'event':'step_update','step_update':{'text_delta':'FIRST'}}),flush=True)\ntime.sleep(0.35)\nprint(json.dumps({'event':'result','result':{'response':'FIXTURE_OK'}}),flush=True)\n")
    stub.chmod(0o700)
    server = b.ThreadedHTTPServer(("127.0.0.1", 0), QuietHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(b, "AGY_BIN", str(stub)):
            status, data = post(server, "/v1/messages", {"messages":[{"role":"user","content":"audit fixture"}],"stream":False}, {"Host":"attacker.invalid", "Origin":"https://attacker.invalid"})
            spawn = json.loads((home/"spawn.json").read_text())
            record("A01_unauthenticated_process_spawn", {"http":status,"body":json.loads(data),"spawn":spawn,"credentials_supplied":False,"untrusted_host_origin":True}, status==200 and "--dangerously-skip-permissions" in spawn['argv'])
            status, data = post(server, "/v1/messages", {"messages":[{"role":"user","content":"FAIL_FIXTURE"}],"stream":True})
            ev = events(data)
            record("A02_agy_failure_becomes_success", {"fake_agy_exit":42,"http":status,"events":ev}, status==200 and ev[-1]['type']=='message_stop' and not any(e['type']=='error' for e in ev))
            start = time.monotonic()
            c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
            c.request("POST", "/v1/messages", json.dumps({"stream":True,"messages":[{"role":"user","content":"fixture timing"}]}), {"Content-Type":"application/json"})
            r = c.getresponse(); first_text = None
            for raw in r:
                if b'"text_delta"' in raw and first_text is None:
                    first_text = round(time.monotonic()-start,3)
            c.close()
            record("A03_agy_buffers_text_until_exit", {"stub_sleep_seconds":0.35,"first_text_delta_seconds":first_text}, first_text is not None and first_text>=0.35)
            status, data = post(server, "/providers/deepseek/v1/messages", {"stream":False,"messages":[{"role":"user","content":"routing fixture"}]})
            record("A04_native_provider_misroutes_to_agy", {"requested_provider":"deepseek","http":status,"model":json.loads(data)['model'],"response":json.loads(data)['content']}, status==200 and 'FIXTURE_OK' in data)

            payload = {"stream":True,"max_tokens":17,"temperature":0.2,"stop_sequences":["STOP"],"tool_choice":{"type":"tool","name":"read_file"},"messages":[{"role":"assistant","content":[{"type":"tool_use","id":"call_1","name":"read_file","input":{"path":"a"}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"call_1","content":"done"}]}]}
            converted = b.anthropic_to_openai_chat(payload,"fixture-model")
            record("A05_tool_history_and_controls_lost", {"input":payload,"output":converted}, 'tool_calls' not in converted['messages'][0] and 'max_tokens' not in converted)
            chunks = [
                {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_a","function":{"name":"tool_a","arguments":""}},{"index":1,"id":"call_b","function":{"name":"tool_b","arguments":""}}]}}]},
                {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\"a\":1}"}},{"index":1,"function":{"arguments":"{\"b\":2}"}}]}}]},
                {"choices":[{"delta":{},"finish_reason":"tool_calls"}]},
            ]
            raw = ''.join('data: '+json.dumps(x)+'\n\n' for x in chunks)+'data: [DONE]\n\n'
            with mock.patch.object(b.urllib.request,"urlopen",return_value=Upstream(raw.encode())):
                status, data = post(server,"/providers/qwen/v1/messages",{"stream":True,"messages":[{"role":"user","content":"parallel tool fixture"}]},{"Authorization":"Bearer synthetic-audit-key"})
            ev=events(data);starts=[e['index'] for e in ev if e['type']=='content_block_start'];stops=[e['index'] for e in ev if e['type']=='content_block_stop']
            record("A06_parallel_tools_corrupt_sse_indices", {"http":status,"start_indices":starts,"stop_indices":stops,"events":ev}, len(set(starts))!=len(starts) or len(stops)!=len(starts))
            raw='data: '+json.dumps({"choices":[{"delta":{"content":"partial"},"finish_reason":"length"}]})+'\n\ndata: [DONE]\n\n'
            with mock.patch.object(b.urllib.request,"urlopen",return_value=Upstream(raw.encode())):
                status,data=post(server,"/providers/qwen/v1/messages",{"stream":True,"messages":[]},{"Authorization":"Bearer synthetic-audit-key"})
            stop=[e['delta']['stop_reason'] for e in events(data) if e['type']=='message_delta']
            record("A07_length_stop_reason_lost",{"upstream_finish_reason":"length","downstream_stop_reasons":stop},stop==['end_turn'])
            newkeys=home/'.config/clhub/keys';newkeys.mkdir(parents=True)
            (newkeys/'grok').write_text('synthetic-audit-key');(newkeys/'grok').chmod(0o600)
            key=b.get_provider_key({'id':'grok','key_env':'AUDIT_UNSET'})
            record("A08_bridge_ignores_new_key_directory",{"new_key_file_exists":True,"resolved_key_present":key is not None},key is None)
            s1,d1=post(server,"/v1/messages/count_tokens",{"messages":[{"role":"user","content":"hello"}]})
            s2,d2=post(server,"/v1/messages/count_tokens",{"messages":[{"role":"user","content":"hello"}],"unknown_padding":"x"*400})
            record("A09_token_estimate_counts_wire_padding",{"same_message":True,"base":json.loads(d1),"padded":json.loads(d2)},json.loads(d2)['input_tokens']-json.loads(d1)['input_tokens']>=100)
    finally:
        server.shutdown();server.server_close();thread.join()

    bindir=home/'.local/bin';bindir.mkdir(parents=True)
    fakeclaude=bindir/'claude'
    fakeclaude.write_text('#!/usr/bin/python3\nimport os,sys,json\nprint(json.dumps({"argv":sys.argv[1:],"profile":os.environ.get("CLAUDE_CONFIG_DIR"),"context":os.environ.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS"),"compact":os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"),"model":os.environ.get("ANTHROPIC_MODEL")}))\n')
    fakeclaude.chmod(0o700)
    def run(args, input=None, timeout=8):
        return subprocess.run(args,env=env,cwd=home,input=input,capture_output=True,text=True,timeout=timeout)
    r=run(['/bin/bash',str(ROOT/'install.sh')])
    record("A10_clean_install",{"returncode":r.returncode,"stdout":r.stdout,"stderr":r.stderr},r.returncode!=0)
    r=run([str(bindir/'clhub'),'ollama','-p','fixture'])
    val=json.loads(r.stdout)
    trust=json.loads((home/'.claude-ollama/.claude.json').read_text())
    record("A11_trust_permissions_and_context",{"launcher":val,"trust_config":trust,"profile_mode":oct((home/'.claude-ollama').stat().st_mode & 0o777)},'--dangerously-skip-permissions' in val['argv'] and int(val['compact'])>int(val['context']))
    r=run([str(bindir/'clhub'),'key','set','../audit-outside-keys'],input='synthetic-audit-key\n')
    record("A12_key_set_directory_traversal",{"returncode":r.returncode,"outside_keys_file_created":(home/'.config/clhub/audit-outside-keys').exists()},(home/'.config/clhub/audit-outside-keys').exists())
    r=run([str(bindir/'clhub'),'key','set','deepseek'],input='synthetic-audit-key\n')
    r=run([str(bindir/'clhub'),'check','deepseek'])
    record("A13_check_ignores_saved_key_and_exits_zero",{"returncode":r.returncode,"stdout":r.stdout,"new_key_mode":oct((home/'.config/clhub/keys/deepseek').stat().st_mode & 0o777)},r.returncode==0 and 'Missing API key' in r.stdout)
    old=home/'.config/clagy/keys';old.mkdir(parents=True)
    (old/'qwen').write_text('synthetic-audit-key');(old/'qwen').chmod(0o644)
    run([str(bindir/'clhub'),'list'])
    copied=home/'.config/clhub/keys/qwen'
    record("A14_migration_does_not_enforce_file_0600",{"old_mode":"0o644","copied_mode":oct(copied.stat().st_mode & 0o777)},copied.stat().st_mode & 0o777 != 0o600)
    marker=home/'injection-marker'
    selector="x' or __import__('pathlib').Path("+repr(str(marker))+").write_text('audit') or '"
    r=run([str(bindir/'clhub'),'run',selector,'--version'])
    record("A15_provider_selector_python_injection",{"returncode":r.returncode,"synthetic_marker_created":marker.exists(),"stderr":r.stderr},marker.exists())
    trace=home/'bash-entry-trace';bashenv=home/'bashenv'
    bashenv.write_text('printf "entry\\n" >> "$AUDIT_TRACE"\n')
    recursive_env={**env,'BASH_ENV':str(bashenv),'AUDIT_TRACE':str(trace)}
    p=subprocess.Popen([str(bindir/'clhub'),'codex','--version'],env=recursive_env,cwd=home,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True)
    timeout=False
    try:
        stdout,stderr=p.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        timeout=True;os.killpg(p.pid,signal.SIGTERM);stdout,stderr=p.communicate()
    entries=len(trace.read_text().splitlines()) if trace.exists() else 0
    record("A16_clean_install_codex_self_recursion",{"timeout_seconds":3,"timed_out":timeout,"shell_entries":entries,"stdout":stdout,"stderr":stderr,"clcd_resolves_to_hub":(bindir/'clcd').resolve()==(ROOT/'clhub')},timeout and entries>2)

summary={'timestamp':datetime.datetime.now(datetime.timezone.utc).isoformat(),'source':'freshly imported checked-in bridge.py; fake upstream/process and isolated HOME','checks':results}
(OUT/'adversarial-results.json').write_text(json.dumps(summary,indent=2,ensure_ascii=False))
print('CHECKS_COMPLETED',len(results))
