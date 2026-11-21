"""Gemini coding agent: exact provider contents, isolated tools, durable history."""

import json
from pathlib import Path
import shlex
import time
from .core import append_jsonl, write_json
from .google_client import GenerationDeadline
from .context import compact


def definition(name, description, properties, required):
    return dict(
        name=name,
        description=description,
        parameters={
            "type": "OBJECT",
            "properties": {k: {"type": "STRING"} for k in properties},
            "required": required,
        },
    )


TOOLS = [
    definition(
        "Bash", "Run a shell command in this workspace.", ["command"], ["command"]
    ),
    definition("Read", "Read a text file.", ["path"], ["path"]),
    definition(
        "Write", "Write a UTF-8 text file.", ["path", "content"], ["path", "content"]
    ),
    definition(
        "Edit",
        "Replace an exact text span in a file.",
        ["path", "old_text", "new_text"],
        ["path", "old_text", "new_text"],
    ),
    definition(
        "Glob", "List matching files under a path.", ["pattern", "path"], ["pattern"]
    ),
    definition(
        "Grep",
        "Search file text with a regular expression.",
        ["pattern", "path"],
        ["pattern"],
    ),
    definition(
        "Skill", "Read the named skill package instructions.", ["name"], ["name"]
    ),
]


def execute(sandbox, name, args, timeout):
    if name == "Bash":
        command = args["command"]
    else:
        # Paths are interpreted inside the container, never on the host.
        code = r"""
import glob,json,pathlib,re,sys
n,a=json.loads(sys.argv[1])
if n=='Read': print(pathlib.Path(a['path']).read_text())
elif n=='Write':
 p=pathlib.Path(a['path']);p.parent.mkdir(parents=True,exist_ok=True);p.write_text(a['content']);print('written',str(p))
elif n=='Edit':
 p=pathlib.Path(a['path']);s=p.read_text();old=a['old_text'];assert old and s.count(old)==1,'old_text must occur exactly once';p.write_text(s.replace(old,a['new_text'],1));print('edited',str(p))
elif n=='Glob':
 print('\n'.join(glob.glob(str(pathlib.Path(a.get('path','.') or '.')/a['pattern']),recursive=True)))
elif n=='Grep':
 root=pathlib.Path(a.get('path','.') or '.');paths=[root] if root.is_file() else root.rglob('*');rx=re.compile(a['pattern']);count=0
 for p in paths:
  if p.is_file():
   try:lines=p.read_text().splitlines()
   except (UnicodeError,OSError):continue
   for i,line in enumerate(lines,1):
    if rx.search(line):print(f'{p}:{i}:{line}');count+=1
    if count>=1000:break
  if count>=1000:break
elif n=='Skill':
 slug=a['name'];assert re.fullmatch(r'[a-zA-Z0-9_-]+',slug),'invalid skill name'
 roots=[pathlib.Path('.agents/skills'),pathlib.Path('inventory/.agents/skills')]
 hits=[r/slug/'SKILL.md' for r in roots if (r/slug/'SKILL.md').is_file()];assert hits,'skill not found';print(hits[0].read_text())
else:raise ValueError('unknown tool')
"""
        command = (
            "python3 -c "
            + shlex.quote(code)
            + " "
            + shlex.quote(json.dumps([name, args]))
        )
    return sandbox.run(command, timeout=max(1, timeout))


def run_agent(
    client,
    sandbox,
    prompt,
    system,
    output,
    *,
    wall_seconds,
    max_calls=None,
    actor=False,
    finished=lambda: False,
    history=None,
    on_turn=lambda calls: None,
    game_started=lambda: False,
):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    contents = list(history or [])
    contents.append({"role": "user", "parts": [{"text": prompt}]})
    started = time.monotonic()
    calls = 0
    clean_exits = 0
    last_wait = client.wait_seconds
    rollovers = 0
    last_request_messages = 0
    while not finished():
        added_char_bound = len(
            json.dumps(contents[last_request_messages:], ensure_ascii=True)
        )
        if getattr(client, "last_prompt_tokens", 0) + added_char_bound >= 750_000:
            rollovers += 1
            write_json(
                output / f"context_before_rollover_{rollovers:03d}.json", contents
            )
            contents = compact(contents, actor=actor, game_started=game_started())
            append_jsonl(
                output / "events.jsonl",
                {
                    "type": "context_rollover",
                    "next_turn": calls + 1,
                    "rollover": rollovers,
                    "reason": "prompt_token_threshold",
                    "game_reset": False,
                    "new_feedback_generated": False,
                },
            )
            client.last_prompt_tokens = 0
            last_request_messages = 0
        active_elapsed = (
            time.monotonic()
            - started
            - ((client.wait_seconds - last_wait) if actor else 0)
        )
        if active_elapsed >= wall_seconds:
            reason = "wall_limit"
            break
        if max_calls is not None and calls >= max_calls:
            reason = "smoke_model_call_limit"
            break
        # Save exact full input and provider response, not only a transcript summary.
        write_json(
            output / "conversation.json", {"system": system, "contents": contents}
        )
        append_jsonl(
            output / "events.jsonl",
            {
                "type": "model_request",
                "turn": calls + 1,
                "contents": contents,
                "system": system,
            },
        )
        try:
            last_request_messages = len(contents)
            response = client.generate(
                contents,
                TOOLS,
                system,
                deadline=started
                + wall_seconds
                + ((client.wait_seconds - last_wait) if actor else 0),
                exempt_backoff=actor,
            )
        except GenerationDeadline:
            reason = "wall_limit"
            break
        calls += 1
        on_turn(calls)
        # Preserve the complete provider content, including opaque thought signatures.
        contents.append(response)
        append_jsonl(
            output / "events.jsonl",
            {"type": "model_response", "turn": calls, "content": response},
        )
        if actor and finished():
            reason = "environment_finished"
            break
        functions = [
            p["functionCall"] for p in response.get("parts", []) if "functionCall" in p
        ]
        if not functions:
            if not actor:
                reason = "agent_finished"
                break
            clean_exits += 1
            if clean_exits >= 8:
                reason = "repeated_clean_exit"
                break
            from .nethack_v4_agent import CONTINUATION_PROMPT

            contents.append({"role": "user", "parts": [{"text": CONTINUATION_PROMPT}]})
            continue
        clean_exits = 0
        parts = []
        tool_wall_limit = False
        for call in functions:
            remaining = max(
                1,
                wall_seconds
                - (
                    time.monotonic()
                    - started
                    - ((client.wait_seconds - last_wait) if actor else 0)
                ),
            )
            result = execute(sandbox, call["name"], call.get("args", {}), remaining)
            append_jsonl(
                output / "events.jsonl",
                {"type": "tool_result", "turn": calls, "call": call, "result": result},
            )
            value = {"name": call["name"], "response": result}
            if "id" in call:
                value["id"] = call["id"]
            parts.append({"functionResponse": value})
            if result.get("sandbox_stopped"):
                tool_wall_limit = True
                break
        contents.append({"role": "user", "parts": parts})
        if tool_wall_limit:
            reason = "wall_limit"
            break
    else:
        reason = "environment_finished"
    write_json(output / "conversation.json", {"system": system, "contents": contents})
    result = {
        "reason": reason,
        "model_calls": calls,
        "context_rollovers": rollovers,
        "active_seconds": time.monotonic()
        - started
        - ((client.wait_seconds - last_wait) if actor else 0),
        "usage": dict(client.usage),
    }
    write_json(output / "agent_result.json", result)
    return result, contents
