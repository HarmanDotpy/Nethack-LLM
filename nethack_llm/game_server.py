"""Pinned NLE process. Only this container can import NLE or see hidden state."""

import argparse
from http.server import HTTPServer
import json
import os
from pathlib import Path
import socket
import time
from .core import write_json
from .nethack_v4_agent import GameBridge, Handler
from .nethack_v4_challenge import ChallengeNetHackController


class UnixHTTPServer(HTTPServer):
    address_family = socket.AF_UNIX

    def server_bind(self):
        # HTTPServer's TCP server_bind assumes a (host, port) address.
        socketserver = __import__("socketserver")
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "nethack", 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--max-actions", type=int, required=True)
    parser.add_argument("--wall-seconds", type=int, required=True)
    parser.add_argument("--smoke-seconds", type=int, default=0)
    args = parser.parse_args()
    out = Path("/evidence")
    token = (out / "capability.txt").read_text().strip()
    controller = ChallengeNetHackController(
        seed=args.seed,
        trace_path=out / "game_trace.jsonl",
        max_primitive_actions=args.max_actions,
    )
    bridge = GameBridge(controller, out, token)
    (out / "nh_http_trace.jsonl").touch()
    Handler.bridge = bridge
    socket_path = "/socket/game.sock"
    server = UnixHTTPServer(socket_path, Handler)
    server.timeout = 0.25
    os.chmod(socket_path, 0o666)
    write_json(out / "actions.json", controller.legal_actions())
    write_json(
        out / "ready.json",
        {
            "nle_version": __import__("nle").__version__,
            "seed": args.seed,
            "single_threaded": True,
        },
    )
    started = time.monotonic()
    waits = 0.0
    try:
        while not controller.finished:
            if args.smoke_seconds and time.monotonic() - started >= args.smoke_seconds:
                controller.truncate("smoke_cutoff")
                break
            if (out / "STOP_SMOKE").exists():
                controller.truncate("smoke_cutoff")
                break
            if (out / "STOP_ERROR").exists():
                controller.truncate("infrastructure_interruption")
                break
            if (out / "STOP_AGENT").exists():
                controller.truncate("native_agent_repeated_clean_exit")
                break
            if (out / "STOP_WALL").exists():
                controller.truncate("game_wall_time_limit")
                break
            if (out / "model_decisions.json").exists():
                controller.record_model_decisions(
                    int(json.loads((out / "model_decisions.json").read_text()))
                )
            waits = 0.0
            pause = out / "infrastructure_wait_seconds.json"
            if pause.exists():
                waits = float(json.loads(pause.read_text()))
            ongoing = out / "infrastructure_pause.json"
            if ongoing.exists():
                pause_record = json.loads(ongoing.read_text())
                waits = pause_record["completed_wait_seconds"] + max(
                    0, time.time() - pause_record["epoch_seconds"]
                )
            if time.monotonic() - started - waits >= args.wall_seconds:
                controller.truncate("game_wall_time_limit")
                break
            server.handle_request()
        if (out / "model_decisions.json").exists():
            controller.record_model_decisions(
                int(json.loads((out / "model_decisions.json").read_text()))
            )
        bridge._persist("finished")
        write_json(out / "backend_manifest.json", controller.backend_manifest)
        write_json(
            out / "environment_result.json",
            {
                "schema": "nethack-llm-environment.v1",
                "seed": args.seed,
                "metrics": controller.metrics,
                "outcome": controller.state.outcome,
                "termination": controller.state.termination,
                "primitive_action_limit": args.max_actions,
                "wall_limit_seconds": args.wall_seconds,
                "active_wall_seconds": time.monotonic() - started - waits,
                "eligible_for_paper": controller.state.termination
                not in {"smoke_cutoff", "infrastructure_interruption"},
            },
        )
    finally:
        server.server_close()
        controller.close()


if __name__ == "__main__":
    main()
