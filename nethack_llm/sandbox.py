"""One networkless Docker tool sandbox; no API keys or host paths are exposed."""

import os
from pathlib import Path
import subprocess
import uuid


NH_CLIENT = r"""#!/usr/bin/env python3
import http.client, json, socket, sys
class Connection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(120)
        self.sock.connect('/run/nethack-game/game.sock')
action = sys.argv[1] if len(sys.argv)==2 else None
if action is None:
    raise SystemExit('usage: ./nh.sh reset|stats|<action>')
method, path, body = ('GET','/stats',None) if action=='stats' else (
    ('POST','/reset',{}) if action=='reset' else ('POST','/step',{'action':action}))
c = Connection('nethack', timeout=120)
c.request(method,path,body=None if body is None else json.dumps(body),headers={
    'Authorization':'Bearer '+CAPABILITY,'Content-Type':'application/json'})
r=c.getresponse(); d=json.loads(r.read())
if d.get('error'):
    print('ERROR:',d['error']); raise SystemExit(1)
if d.get('warning'): print('WARNING:',d['warning'])
if 'observation' in d: print(d['observation'])
print('---')
s=d.get('stats',{})
if s: print('Score:{} HP:{}/{} Dlvl:{} XL:{} Steps:{}'.format(
    s.get('score',0),s.get('hp',0),s.get('max_hp',0),s.get('dungeon_level',0),
    s.get('exp_level',0),s.get('steps',0)))
if d.get('game_over'):print('GAME OVER: {} | Final Score: {}'.format(s.get('death_reason',''),s.get('max_score',0)))
"""


def write_nh_client(workspace, token):
    # Capability authorizes only this one game's public interface, not a provider.
    text = NH_CLIENT.replace(
        "import http.client, json, socket, sys",
        "import http.client, json, socket, sys\nCAPABILITY = " + repr(token),
    )
    path = Path(workspace) / "nh.sh"
    path.write_text(text)
    path.chmod(0o555)


class Sandbox:
    def __init__(self, workspace, image, socket_dir=None, readonly=()):
        self.name = "nethack-llm-tools-" + uuid.uuid4().hex
        self.workspace = Path(workspace).resolve()
        self.image = image
        self.socket_dir = socket_dir
        self.readonly = readonly

    def __enter__(self):
        # Some shared/rootless Docker daemons cannot traverse owner-only host
        # workspace directories to bind individual protected files. Allow
        # traversal/listing for runtime mount setup; all writes remain owner-only.
        # Provider keys and raw host evidence are never in this directory.
        self.workspace.chmod(0o755)
        command = [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            self.name,
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "256",
            "--memory",
            "24g",
            "--cpus",
            "8",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=512m,mode=1777",
            "--mount",
            f"type=bind,src={self.workspace},dst=/workspace",
            "--workdir",
            "/workspace",
            "--env",
            "HOME=/tmp",
            "--env",
            "NETHACK_WORKSPACE_ROOT=/workspace",
            "--env",
            "PYTHONPATH=/workspace:/workspace/feedback/protocol",
        ]
        if self.socket_dir:
            command += [
                "--mount",
                f"type=bind,src={Path(self.socket_dir).resolve()},dst=/run/nethack-game,readonly",
            ]
        for source, destination in self.readonly:
            command += [
                "--mount",
                f"type=bind,src={Path(source).resolve()},dst={destination},readonly",
            ]
        command += [self.image, "sleep", "infinity"]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode:
            self.__exit__(None, None, None)
            raise RuntimeError("Tool sandbox failed to start: " + result.stderr.strip())
        return self

    def run(self, command, timeout=120):
        try:
            result = subprocess.run(
                ["docker", "exec", self.name, "bash", "-lc", command],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            output = result.stdout + result.stderr
            return {
                "exit_code": result.returncode,
                "output": output[:65536],
                "output_truncated": len(output) > 65536,
            }
        except subprocess.TimeoutExpired as exc:
            # A Docker exec child can outlive the host client. Kill the sandbox
            # before propagating an error; never run a later tool alongside it.
            self.__exit__(None, None, None)
            output = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(output, bytes):
                output = output.decode(errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            return {
                "exit_code": 124,
                "output": (
                    output
                    + stderr
                    + "\nPhase/tool wall limit reached; sandbox stopped."
                )[:65536],
                "output_truncated": len(output + stderr) > 65536,
                "sandbox_stopped": True,
            }

    def __exit__(self, *exc):
        subprocess.run(
            ["docker", "rm", "-f", self.name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
