#!/usr/bin/env python3
"""Run one command in the interactive desktop (Session 1) of the Windows game host.

No resident process on Windows: each call triggers a one-shot interactive scheduled
task via scripts/remote_bridge.ps1 -Trigger. The task executes the command in
Session 1 (same Win32 capture/input as a local admin PowerShell) and deletes itself.

Usage:
  python3 scripts/remote_run.py "scripts/nav_ctrl.py preflight"
  python3 scripts/remote_run.py --timeout 180 ".\\.venv\\Scripts\\python.exe scripts\\observe.py --json"
"""
import argparse
import json
import os
import subprocess
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WIN_ROOT = r"C:\Games\hsr-achievement-agent"
DEFAULT_HOST = os.environ.get("HSR_WIN_HOST", "Admin@192.168.1.2")
BRIDGE = WIN_ROOT + r"\scripts\remote_bridge.ps1"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", help="Command line to run in Session 1 (cwd = repo root)")
    ap.add_argument("--host", default=DEFAULT_HOST, help="SSH host (default: Admin@192.168.1.2)")
    ap.add_argument("--timeout", type=int, default=120, help="Command timeout in seconds")
    ap.add_argument("--wait", type=int, default=90, help="Max seconds to wait for response")
    ap.add_argument("--json", action="store_true", help="Print full JSON response")
    args = ap.parse_args()

    ssh_base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", args.host]
    ps_call = lambda flags: (
        'powershell -NoProfile -ExecutionPolicy Bypass -File "' + BRIDGE + '" ' + flags
    )

    req = {"id": uuid.uuid4().hex[:8], "command": args.command, "timeout": args.timeout}
    local_dir = os.path.join(ROOT, ".remote")
    os.makedirs(local_dir, exist_ok=True)
    local_req = os.path.join(local_dir, "request.json")
    with open(local_req, "w", encoding="utf-8", newline="\n") as f:
        json.dump(req, f, ensure_ascii=False)

    r = subprocess.run(
        ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
         local_req, f'{args.host}:{WIN_ROOT.replace(chr(92), chr(47))}/.remote/request.json'],
        capture_output=True, text=True,
    )
    if r.returncode:
        sys.exit("scp request failed: " + r.stderr.strip())

    r = subprocess.run(ssh_base + [ps_call("-Trigger")], capture_output=True, text=True)
    if r.returncode or "triggered" not in r.stdout:
        sys.exit("trigger failed: " + (r.stdout + r.stderr).strip())

    r = subprocess.run(ssh_base + [ps_call(f"-WaitResponse {args.wait}")],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        data = json.loads(r.stdout.strip())
    except ValueError:
        sys.exit("bad bridge response: " + (r.stdout + r.stderr).strip())

    if data.get("id") != req["id"]:
        sys.exit("stale bridge response (expected %s, got %s)" % (req["id"], data.get("id")))

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(data.get("stdout", ""))
        sys.stderr.write(data.get("stderr", ""))
        print("\n[bridge] session=%s exit=%s ok=%s %.1fs" % (
            data.get("session_id"), data.get("exit_code"),
            data.get("ok"), data.get("duration_ms", 0) / 1000.0),
            file=sys.stderr)
    sys.exit(0 if (data.get("ok") and data.get("exit_code") == 0) else 1)


if __name__ == "__main__":
    main()
