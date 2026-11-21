"""Deterministic context rollover without resetting a game or inventing feedback."""

import copy
import json
from .nethack_v4_agent import CONTINUATION_PROMPT


def compact(contents, *, actor, game_started=True, max_chars=250_000):
    turns = [i for i, row in enumerate(contents) if row["role"] == "model"]
    if not turns:
        raise RuntimeError("Cannot compact a context without completed turns")
    reminder = (
        CONTINUATION_PROMPT
        if actor and game_started
        else contents[0]["parts"][0]["text"]
    )
    reminder += "\nEarlier conversation has been rolled over for the context window. The workspace and current game/inventory are unchanged. Read your durable notes and current public state/evidence as needed. Earlier tool outputs below may be shortened excerpts, not new observations."
    for keep in range(min(6, len(turns)), 0, -1):
        tail = copy.deepcopy(contents[turns[-keep] :])
        for row in tail:
            for part in row.get("parts", []):
                response = part.get("functionResponse", {}).get("response", {})
                output = response.get("output")
                if isinstance(output, str) and len(output) > 4000:
                    response["output"] = (
                        output[:3000]
                        + "\n[Earlier output shortened during context rollover]\n"
                        + output[-1000:]
                    )
                    response["output_truncated"] = True
        result = [{"role": "user", "parts": [{"text": reminder}]}] + tail
        if len(json.dumps(result, ensure_ascii=True)) <= max_chars:
            return result
    # Retain the last complete call/result exchange, with shorter excerpts.
    for row in result:
        for part in row.get("parts", []):
            response = part.get("functionResponse", {}).get("response", {})
            if isinstance(response.get("output"), str):
                response["output"] = (
                    response["output"][:250]
                    + "\n[Earlier output shortened; reread workspace if needed]"
                )
                response["output_truncated"] = True
    if len(json.dumps(result, ensure_ascii=True)) > max_chars:
        raise RuntimeError(
            "Context cannot be rolled over safely within the configured envelope"
        )
    return result
