#!/usr/bin/env python3
"""Read metadata and narrowly allowlisted profile fields; never export secrets."""
import datetime
import hashlib
import json
from pathlib import Path
import stat
import subprocess

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
before=json.loads((HERE/'baseline-before.json').read_text())
def metadata(p):
    if not p.exists():return {'path':str(p),'exists':False}
    s=p.stat()
    return {'path':str(p),'mode':oct(stat.S_IMODE(s.st_mode)),'size':s.st_size,'mtime_ns':s.st_mtime_ns,'mtime_utc':datetime.datetime.fromtimestamp(s.st_mtime,datetime.timezone.utc).isoformat()}
host=Path.home()/'.claude.json';hm=metadata(host)
hm['sha256']=hashlib.sha256(host.read_bytes()).hexdigest()
profiles=[]
for provider in json.loads((ROOT/'providers.json').read_text())['providers']:
    p=Path.home()/provider['profile'];item=metadata(p);cfg=p/'.claude.json';item['config_metadata']=metadata(cfg)
    if cfg.exists():
        obj=json.loads(cfg.read_text())
        item['config_safe_fields']={'hasCompletedOnboarding':obj.get('hasCompletedOnboarding'),'trusted_project_count':sum(v.get('hasTrustDialogAccepted') is True for v in obj.get('projects',{}).values()),'audit_cwd_trusted':obj.get('projects',{}).get(str(ROOT),{}).get('hasTrustDialogAccepted')}
    profiles.append(item)
keys=Path.home()/'.config/clhub/keys'
km=[metadata(keys)]+([metadata(p) for p in sorted(keys.iterdir())] if keys.exists() else [])
hashes={f:hashlib.sha256((ROOT/f).read_bytes()).hexdigest() for f in before['source_sha256']}
r=subprocess.run(['git','status','--short'],cwd=ROOT,capture_output=True,text=True)
after={'timestamp':datetime.datetime.now(datetime.timezone.utc).isoformat(),'host':hm,'host_unchanged':all(hm[k]==before['host'][k] for k in ['sha256','size','mtime_ns']),'profiles':profiles,'key_metadata_only':km,'source_sha256':hashes,'source_unchanged':hashes==before['source_sha256'],'git_status':r.stdout}
(HERE/'baseline-after.json').write_text(json.dumps(after,indent=2))
print(json.dumps(after,indent=2))
