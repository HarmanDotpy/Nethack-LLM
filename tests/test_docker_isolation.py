"""Opt-in real-container checks; these make no provider calls."""

import os
from pathlib import Path
import shlex
import shutil
import uuid
import pytest
from nethack_llm.sandbox import Sandbox

pytestmark = pytest.mark.skipif(
    os.environ.get("NETHACK_TEST_DOCKER") != "1",
    reason="Set NETHACK_TEST_DOCKER=1 after building the agent image",
)


def test_no_host_credentials_nle_or_network_and_readonly_feedback():
    root = Path(__file__).parents[1] / "runs" / ("isolation-test-" + uuid.uuid4().hex)
    workspace = root / "workspace"
    feedback = workspace / "feedback"
    feedback.mkdir(parents=True)
    (feedback / "immutable.txt").write_text("unchanged")
    (workspace / "nh.sh").write_text("protected game client")
    canary = root / "host_only_secret.txt"
    canary.write_text("host-only-canary")
    probe = """import importlib.util,os,pathlib,socket
assert importlib.util.find_spec('nle') is None
assert not os.environ.get('GEMINI_API_KEY') and not os.environ.get('GOOGLE_API_KEY')
assert not pathlib.Path('/var/run/docker.sock').exists()
try:pathlib.Path('/workspace/nh.sh').write_text('tampered')
except OSError:pass
else:raise AssertionError('Game interface unexpectedly writable')
try:socket.create_connection(('1.1.1.1',443),timeout=1)
except OSError:pass
else:raise AssertionError('Network unexpectedly available')
try:pathlib.Path('/workspace/feedback/immutable.txt').write_text('tampered')
except OSError:pass
else:raise AssertionError('Feedback unexpectedly writable')
assert not pathlib.Path(HOST_CANARY).exists()
print('isolation PASS')
""".replace("HOST_CANARY", repr(str(canary.resolve())))
    try:
        with Sandbox(
            workspace,
            "nethack-llm-agent:1",
            readonly=[
                (feedback, "/workspace/feedback"),
                (workspace / "nh.sh", "/workspace/nh.sh"),
            ],
        ) as sandbox:
            result = sandbox.run("python3 -c " + shlex.quote(probe))
            assert result["exit_code"] == 0, result
            assert "isolation PASS" in result["output"]
        assert (feedback / "immutable.txt").read_text() == "unchanged"
    finally:
        shutil.rmtree(root)
