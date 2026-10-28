#!/usr/bin/env python3
"""Capture authorized audit commands; never inspect credentials."""
import datetime
import json
import os
from pathlib import Path
import signal
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
COMMANDS = [
    (["python3", "test_hub.py"], 150),
    (["clhub", "list"], 15),
    (["clhub", "check", "agy"], 15),
    (["clhub", "check", "deepseek"], 20),
    (["clds", "-p", "Reply with CODEX_AUDIT_DEEPSEEK_OK"], 90),
    (["clhub", "agy", "-p", "Reply with CODEX_AUDIT_AGY_OK"], 90),
]

for i, (argv, timeout) in enumerate(COMMANDS, 1):
    started = datetime.datetime.now(datetime.timezone.utc).isoformat()
    print(f"START {i}: {argv}", flush=True)
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    t = time.monotonic()
    proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, start_new_session=True)
    timed_out = False
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            output, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            output, _ = proc.communicate()
    result = dict(argv=argv, cwd=str(ROOT), start_utc=started,
                  duration_seconds=round(time.monotonic()-t, 3),
                  timeout_seconds=timeout, timed_out=timed_out,
                  returncode=proc.returncode, output=output)
    (OUT / f"required-{i}.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
    print(json.dumps(result, ensure_ascii=False), flush=True)
