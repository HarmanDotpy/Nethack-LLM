"""Host-only Gemini requests with complete, credential-free wire evidence."""

import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.request
import uuid
from .core import write_json


class GenerationDeadline(RuntimeError):
    """The enclosing actor/reflection wall budget expired before a response."""


class Gemini:
    def __init__(
        self, model, output, thinking="MEDIUM", max_output=32768, pause_file=None
    ):
        self.model, self.output, self.thinking = model, Path(output), thinking
        self.max_output, self.pause_file = max_output, pause_file
        key_path = os.environ.get("GEMINI_API_KEY_FILE")
        self.key = (
            Path(key_path).read_text().strip()
            if key_path
            else (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
        )
        if not self.key:
            raise RuntimeError(
                "Set GEMINI_API_KEY_FILE to a protected file outside this repo"
            )
        self.usage = dict(
            prompt_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
            thinking_tokens_already_in_output=0,
            unknown_output_reservations=0,
        )
        self.wait_seconds = 0.0
        self.last_prompt_tokens = 0

    def generate(self, contents, tools, system, *, deadline=None, exempt_backoff=False):
        payload = dict(
            systemInstruction={"parts": [{"text": system}]},
            contents=contents,
            tools=[{"functionDeclarations": tools}],
            generationConfig={
                "maxOutputTokens": self.max_output,
                "thinkingConfig": {"thinkingLevel": self.thinking},
            },
        )
        for attempt in range(6):
            if deadline is not None and time.monotonic() >= deadline:
                raise GenerationDeadline("Phase wall budget expired")
            folder = self.output / uuid.uuid4().hex
            folder.mkdir(parents=True)
            write_json(
                folder / "request.json",
                {"model": self.model, "body": payload, "attempt": attempt + 1},
            )
            request = urllib.request.Request(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                + self.model
                + ":generateContent",
                data=json.dumps(payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": self.key,
                },
                method="POST",
            )
            started = time.time()
            write_json(folder / "dispatch.json", {"epoch_seconds": started})
            try:
                timeout = (
                    300
                    if deadline is None
                    else max(0.1, min(300, deadline - time.monotonic()))
                )
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    status, raw = response.status, response.read()
            except urllib.error.HTTPError as exc:
                status, raw = exc.code, exc.read()
            except (TimeoutError, urllib.error.URLError, OSError) as exc:
                self.usage["unknown_output_reservations"] += self.max_output
                write_json(
                    folder / "unknown.json",
                    {
                        "error_type": type(exc).__name__,
                        "error": str(exc).replace(self.key, "[REDACTED]"),
                        "output_reservation": self.max_output,
                    },
                )
                status, raw = 0, b""
                write_json(self.output / "usage.json", self.usage)
            if raw:
                (folder / "response.json").write_bytes(raw)
            write_json(
                folder / "status.json",
                {"http_status": status, "elapsed_seconds": time.time() - started},
            )
            if status == 200:
                data = json.loads(raw)
                if data.get("modelVersion") != self.model:
                    raise RuntimeError(
                        "Returned model identity differs from requested model; response retained"
                    )
                if not data.get("candidates"):
                    raise RuntimeError(
                        "Gemini returned no candidate; evidence retained"
                    )
                usage = data.get("usageMetadata", {})
                self.last_prompt_tokens = usage.get("promptTokenCount",0)
                thought = usage.get("thoughtsTokenCount", 0)
                self.usage["prompt_tokens"] += usage.get("promptTokenCount", 0)
                self.usage["cached_input_tokens"] += usage.get(
                    "cachedContentTokenCount", 0
                )
                self.usage["output_tokens"] += (
                    usage.get("candidatesTokenCount", 0) + thought
                )
                self.usage["thinking_tokens_already_in_output"] += thought
                write_json(self.output / "usage.json", self.usage)
                return data["candidates"][0]["content"]
            if status not in {0, 429, 500, 502, 503, 504}:
                raise RuntimeError(
                    f"Gemini HTTP {status}; see retained response in {folder}"
                )
            if attempt == 5:
                raise RuntimeError(
                    "Gemini transport retries exhausted; retain attempt for resume"
                )
            delay = min(120, 10 * 2**attempt)
            if deadline is not None and not exempt_backoff:
                delay = max(0, min(delay, deadline - time.monotonic()))
            if not delay:
                raise GenerationDeadline(
                    "Phase wall budget expired during transport retry"
                )
            pause_marker = None
            if self.pause_file:
                pause_marker = Path(self.pause_file).with_name(
                    "infrastructure_pause.json"
                )
                write_json(
                    pause_marker,
                    {
                        "epoch_seconds": time.time(),
                        "completed_wait_seconds": self.wait_seconds,
                    },
                )
            wait_started = time.monotonic()
            time.sleep(delay)
            waited = time.monotonic() - wait_started
            self.wait_seconds += waited
            if deadline is not None and exempt_backoff:
                deadline += waited
            if self.pause_file:
                write_json(self.pause_file, self.wait_seconds)
                pause_marker.unlink(missing_ok=True)
        raise AssertionError("unreachable")
