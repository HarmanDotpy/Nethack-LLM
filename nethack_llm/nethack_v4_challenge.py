"""Pinned NetHackChallenge controller with a Yippee-compatible public surface."""

from __future__ import annotations

from collections import deque
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from .core import append_jsonl, write_json
from .environment import EpisodeState


OBSERVATION_KEYS = (
    "glyphs", "chars", "colors", "specials", "blstats", "message",
    "inv_glyphs", "inv_strs", "inv_letters", "inv_oclasses", "tty_chars",
    "tty_colors", "tty_cursor", "screen_descriptions", "misc",
)

_ENUM_TO_NAME = {
    "N": "north", "S": "south", "E": "east", "W": "west",
    "NE": "northeast", "NW": "northwest", "SE": "southeast",
    "SW": "southwest", "UP": "up", "DOWN": "down", "WAIT": "wait",
    "ANNOTATE": "annotate", "APPLY": "apply", "CALL": "call",
    "CAST": "cast", "CHAT": "chat", "CLOSE": "close", "DIP": "dip",
    "DROP": "drop", "DROPTYPE": "droptype", "EAT": "eat",
    "ENGRAVE": "engrave", "ENHANCE": "enhance", "ESC": "esc",
    "FIGHT": "fight", "FIRE": "fire", "FORCE": "force",
    "INVENTORY": "inventory", "INVOKE": "invoke", "JUMP": "jump",
    "KICK": "kick", "LOOK": "look", "LOOT": "loot",
    "MONSTER": "monster", "OFFER": "offer", "OPEN": "open",
    "OVERVIEW": "overview", "PAY": "pay", "PICKUP": "pickup",
    "PRAY": "pray", "PUTON": "puton", "QUAFF": "quaff",
    "QUIT": "quit", "QUIVER": "quiver", "READ": "read", "REMOVE": "remove",
    "RIDE": "ride", "RUB": "rub", "SEARCH": "search", "SIT": "sit",
    "SWAP": "swap", "TAKEOFF": "takeoff", "TAKEOFFALL": "takeoffall",
    "TELEPORT": "teleport", "THROW": "throw", "TIP": "tip",
    "TRAVEL": "travel", "TURN": "turn", "TWOWEAPON": "twoweapon",
    "UNTRAP": "untrap", "WEAR": "wear", "WIELD": "wield",
    "WIPE": "wipe", "ZAP": "zap",
}

_DESCRIPTIONS = {
    "north": "move north", "south": "move south", "east": "move east",
    "west": "move west", "northeast": "move northeast",
    "northwest": "move northwest", "southeast": "move southeast",
    "southwest": "move southwest", "up": "go up a staircase",
    "down": "go down a staircase", "wait": "wait one move",
    "more": "dismiss a --More-- prompt", "enter": "press enter",
    "confirm": "confirm a cursor position or selection",
    "escape": "cancel the current prompt", "inventory": "show inventory",
    "apply": "apply a tool", "eat": "eat something", "engrave": "engrave",
    "fight": "force-fight", "fire": "fire ammunition", "kick": "kick",
    "open": "open", "close": "close", "pickup": "pick up items",
    "pray": "pray", "quaff": "drink", "read": "read", "search": "search",
    "throw": "throw", "travel": "travel using the map cursor",
    "wear": "wear armor", "wield": "wield an item", "zap": "zap a wand",
}

_BORING_ENTITIES = {
    "", "floor of a room", "wall", "dark part of a room", "corridor",
    "stone", "doorway", "open door",
}

_BLSTAT_NAMES = (
    "x", "y", "strength_percentage", "strength", "dexterity",
    "constitution", "intelligence", "wisdom", "charisma", "score",
    "hitpoints", "max_hitpoints", "depth", "gold", "energy", "max_energy",
    "armor_class", "monster_level", "experience_level", "experience_points",
    "time", "hunger_state", "carrying_capacity", "dungeon_number",
    "level_number", "condition", "alignment",
)


def _decode_bytes(value: Any) -> str:
    return bytes(int(item) for item in value).split(b"\0", 1)[0].decode(
        "latin-1", errors="replace"
    ).strip()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ChallengeNetHackController:
    """One deterministic, full-keyboard ``NetHackChallenge-v0`` episode."""

    def __init__(
        self,
        *,
        seed: int | tuple[int, int],
        trace_path: Path,
        max_primitive_actions: int = 10_000,
    ) -> None:
        import gym
        import nle  # noqa: F401 - registers NetHackChallenge-v0
        from gym import spaces
        from nle.nethack.nethack import Nethack

        pair = (int(seed), int(seed)) if isinstance(seed, int) else tuple(seed)
        if len(pair) != 2 or min(pair) < 0:
            raise ValueError("seed must be a nonnegative pair")
        if max_primitive_actions <= 0:
            raise ValueError("max_primitive_actions must be positive")
        self.seed_pair = (int(pair[0]), int(pair[1]))
        self.trace_path = trace_path
        self.max_primitive_actions = int(max_primitive_actions)
        self.role = "valkyrie_dwarf_lawful"
        self._env = gym.make(
            "NetHackChallenge-v0",
            character="val-dwa-law-fem",
            max_episode_steps=self.max_primitive_actions,
            no_progress_timeout=self.max_primitive_actions,
            observation_keys=OBSERVATION_KEYS,
        )
        raw = self._env.unwrapped
        nh = raw.nethack
        nh.set_initial_seeds = Nethack.set_initial_seeds.__get__(nh)
        nh.set_current_seeds = Nethack.set_current_seeds.__get__(nh)
        nh.get_current_seeds = Nethack.get_current_seeds.__get__(nh)
        nh.set_initial_seeds(self.seed_pair[0], self.seed_pair[1], False)

        # Challenge already has the full command set. Add the seven remaining
        # printable bytes so text/menu responses never depend on prompt parsing.
        actions = list(raw.actions)
        values = {int(action) for action in actions}
        actions.extend(value for value in range(32, 127) if value not in values)
        raw.actions = tuple(actions)
        action_space = spaces.Discrete(len(actions))
        current = self._env
        while True:
            current.action_space = action_space
            if not hasattr(current, "env"):
                break
            current = current.env

        self._value_to_index: dict[int, int] = {}
        self._name_to_index: dict[str, int] = {}
        for index, action in enumerate(actions):
            value = int(action)
            self._value_to_index.setdefault(value, index)
            enum_name = getattr(action, "name", None)
            enum_type = type(action).__name__
            if enum_name in _ENUM_TO_NAME:
                name = _ENUM_TO_NAME[enum_name]
                if "Longer" in enum_type and name in {
                    "north", "south", "east", "west", "northeast",
                    "northwest", "southeast", "southwest",
                }:
                    name = "far " + name
                self._name_to_index.setdefault(name, index)
            if 32 <= value <= 126:
                self._name_to_index.setdefault(chr(value), index)
        aliases = {
            "more": 13, "enter": 13, "confirm": ord("."), "escape": 27,
            "esc": 27, "space": 32, "yes": ord("y"), "no": ord("n"),
        }
        for name, value in aliases.items():
            self._name_to_index[name] = self._value_to_index[value]

        self._obs: dict[str, Any] | None = None
        self._started = False
        self._finished = False
        self._outcome: str | None = None
        self._termination: str | None = None
        self._forfeit_error: str | None = None
        self._actions = 0
        self._invalid_actions = 0
        self._model_decisions = 0
        self._episode_return = 0.0
        self._max_score = 0
        self._max_depth = 1
        self._max_experience_level = 1
        self._max_game_time = 0
        self._last_message = ""
        self._last_meaningful_status: dict[str, int] = {}
        self._decision_count = 0
        self._recent: deque[dict[str, Any]] = deque(maxlen=8)

    @property
    def finished(self) -> bool:
        return self._finished

    @property
    def state(self) -> EpisodeState:
        return EpisodeState(self._outcome, self._termination, self._actions)

    @property
    def backend_manifest(self) -> dict[str, Any]:
        import nle

        package_root = Path(nle.__file__).resolve().parent
        library = package_root / "libnethack.so"
        extension = next(package_root.glob("_pynethack*.so"))
        return {
            "gym_id": "NetHackChallenge-v0",
            "nle_version": str(getattr(nle, "__version__", "unknown")),
            "nle_module": str(Path(nle.__file__).resolve()),
            "libnethack_sha256": _sha256(library),
            "pynethack_sha256": _sha256(extension),
            "character": "val-dwa-law-fem",
            "max_episode_steps": self.max_primitive_actions,
            "printable_action_count": 95,
        }

    def _emit(self, row: dict[str, Any]) -> None:
        append_jsonl(self.trace_path, row)

    def reset(self) -> dict[str, Any]:
        if self._started:
            raise RuntimeError("NetHack episode was already reset")
        observation = self._env.reset()
        if isinstance(observation, tuple):
            observation = observation[0]
        self._obs = observation
        self._started = True
        self._update_stats()
        seeds = tuple(int(value) for value in self._env.unwrapped.nethack.get_current_seeds()[:2])
        if seeds != self.seed_pair:
            raise RuntimeError(f"Challenge seed mismatch: expected {self.seed_pair}, got {seeds}")
        self._emit({
            "type": "episode_start",
            "epoch_seconds": time.time(),
            "environment": "NetHackChallenge-v0",
            "seed_pair": list(self.seed_pair),
            "character": "val-dwa-law-fem",
            "max_episode_steps": self.max_primitive_actions,
            "public_observation_sha256": self._public_observation_sha256(),
        })
        return self.observe()

    def _status(self) -> dict[str, int]:
        if self._obs is None:
            return {"score": 0, "hitpoints": 0, "max_hitpoints": 0, "depth": 1,
                    "experience_level": 1, "time": 0}
        blstats = self._obs["blstats"]
        return {
            name: int(blstats[index])
            for index, name in enumerate(_BLSTAT_NAMES)
            if index < len(blstats)
        }

    def _message(self) -> str:
        if self._obs is None:
            return ""
        row = self._obs["tty_chars"][0]
        return "".join(chr(int(value)) if 32 <= int(value) < 127 else " " for value in row).rstrip()

    def _has_more(self) -> bool:
        if self._obs is None:
            return False
        return any(
            "--More--" in "".join(
                chr(int(value)) if 32 <= int(value) < 127 else " " for value in row
            )
            for row in self._obs["tty_chars"]
        )

    def _update_stats(self) -> None:
        status = self._status()
        self._max_score = max(self._max_score, int(status.get("score", 0)))
        self._max_depth = max(self._max_depth, int(status.get("depth", 1)))
        self._max_experience_level = max(
            self._max_experience_level, int(status.get("experience_level", 1))
        )
        self._max_game_time = max(self._max_game_time, int(status.get("time", 0)))
        message = self._message()
        if message:
            self._last_message = message
        if int(status.get("max_hitpoints", 0)) > 0:
            self._last_meaningful_status = dict(status)

    def _effective_status(self) -> dict[str, int]:
        status = self._status()
        if self._finished and int(status.get("max_hitpoints", 0)) <= 0:
            return dict(self._last_meaningful_status or status)
        return status

    def _public_observation_sha256(self) -> str:
        value = self.observe()
        encoded = json.dumps(
            value, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    @property
    def metrics(self) -> dict[str, Any]:
        status = self._effective_status()
        return {
            "max_depth": self._max_depth,
            "max_experience_level": self._max_experience_level,
            "max_score": self._max_score,
            "survival_time": self._max_game_time,
            "final_depth": int(status.get("depth", self._max_depth)),
            "final_experience_level": int(
                status.get("experience_level", self._max_experience_level)
            ),
            "final_score": int(status.get("score", self._max_score)),
            "primitive_actions": self._actions,
            "invalid_actions": self._invalid_actions,
            "model_decisions": self._model_decisions,
            "episode_return": self._episode_return,
            "death_cause": self._last_message if self._outcome == "died" else None,
            "end_reason": self._termination,
            "ascended": self._outcome == "ascended",
            "escaped": self._outcome == "escaped",
            "quit": self._outcome == "quit",
            "died": self._outcome == "died",
        }

    def _inventory(self) -> list[dict[str, Any]]:
        if self._obs is None:
            return []
        rows: list[dict[str, Any]] = []
        for letter, description, glyph, object_class in zip(
            self._obs["inv_letters"], self._obs["inv_strs"],
            self._obs["inv_glyphs"], self._obs["inv_oclasses"],
        ):
            value = int(letter)
            if value <= 0:
                continue
            rows.append({
                "letter": chr(value), "description": _decode_bytes(description),
                "glyph": int(glyph), "object_class": int(object_class),
            })
        return rows

    def _entities(self) -> list[dict[str, Any]]:
        if self._obs is None:
            return []
        status = self._status()
        player = (int(status.get("x", -1)), int(status.get("y", -1)))
        rows: list[dict[str, Any]] = []
        descriptions = self._obs["screen_descriptions"]
        for y in range(descriptions.shape[0]):
            for x in range(descriptions.shape[1]):
                description = _decode_bytes(descriptions[y, x])
                if not description or description in _BORING_ENTITIES or (x, y) == player:
                    continue
                rows.append({"x": x, "y": y, "description": description})
        return rows

    def observe(self) -> dict[str, Any]:
        if self._obs is None:
            return {
                "observation": "Game not started. Run ./nh.sh reset.",
                "ascii_screen": "", "messages": [], "status": self._status(),
                "inventory": [], "visible_entities": [], "menu_state": {},
                "finished": self._finished,
            }
        tty = self._obs["tty_chars"]
        map_lines = [
            "".join(chr(int(value)) if 32 <= int(value) < 127 else " " for value in row).rstrip()
            for row in tty[1:22]
        ]
        ascii_map = "\n".join(map_lines)
        status = self._status()
        cursor_y, cursor_x = (int(value) for value in self._obs["tty_cursor"])
        cursor = {"x": cursor_x, "y": cursor_y - 1}
        player = {"x": int(status.get("x", 0)), "y": int(status.get("y", 0))}
        entities = self._entities()
        inventory = self._inventory()
        misc = [int(value) for value in self._obs.get("misc", [])]
        menu_state = {
            "yes_no": bool(misc[0]) if len(misc) > 0 else False,
            "text_input": bool(misc[1]) if len(misc) > 1 else False,
            "waiting_for_space": bool(misc[2]) if len(misc) > 2 else False,
            "more_prompt": self._has_more(),
        }
        position = f"(x={player['x']}, y={player['y']})"
        if cursor != player and 0 <= cursor["y"] < 21:
            position += (
                f"\ncursor: (x={cursor['x']}, y={cursor['y']}) - targeting/travel mode"
            )
        entity_text = "\n".join(
            f"({row['x']},{row['y']}): {row['description']}" for row in entities
        ) or "(none)"
        inventory_text = "\n".join(
            f"{row['letter']} - {row['description']}" for row in inventory
        ) or "(empty)"
        rendered = "\n\n".join((
            f"message:\n{self._message()}", f"map:\n{ascii_map}",
            f"position:\n{position}", f"entities:\n{entity_text}",
            f"inventory:\n{inventory_text}",
            "statistics:\n" + json.dumps(status, ensure_ascii=True, sort_keys=True),
            "input_mode:\n" + json.dumps(menu_state, sort_keys=True),
        ))
        return {
            "observation": rendered,
            "ascii_screen": ascii_map,
            "messages": [self._message()],
            "status": status,
            "character": {
                "role": "Valkyrie", "race": "dwarf", "alignment": "lawful",
                "gender": "female",
            },
            "inventory": inventory,
            "visible_entities": entities,
            "player_position": player,
            "cursor_position": cursor,
            "menu_state": menu_state,
            "recent_decisions": list(self._recent),
            "finished": self._finished,
        }

    def legal_actions(self) -> list[dict[str, str]]:
        named = sorted(name for name in self._name_to_index if len(name) > 1)
        rows = [
            {"action": name, "description": _DESCRIPTIONS.get(name, name.replace("_", " "))}
            for name in named
        ]
        rows.extend({"action": chr(value), "description": "printable NetHack key"}
                    for value in range(32, 127))
        return rows

    def _resolve_action(self, action: str) -> int:
        if len(action) == 1 and 32 <= ord(action) <= 126:
            return self._value_to_index[ord(action)]
        key = action.strip().lower()
        if key in self._name_to_index:
            return self._name_to_index[key]
        self._invalid_actions += 1
        raise ValueError(f"invalid NetHack action: {action!r}")

    def _finish(self, info: dict[str, Any]) -> None:
        from nle import nethack

        how_done = self._env.unwrapped.nethack.how_done()
        if bool(info.get("is_ascended")) or how_done == nethack.ASCENDED:
            self._outcome, self._termination = "ascended", "ascended"
        elif (
            bool(info.get("TimeLimit.truncated", False))
            or int(info.get("end_status", 0)) == -1
            or self._actions >= self.max_primitive_actions
        ):
            self._outcome, self._termination = "truncated", "environment_step_limit"
        elif how_done == nethack.ESCAPED:
            self._outcome, self._termination = "escaped", "escaped"
        elif how_done == nethack.QUIT:
            self._outcome, self._termination = "quit", "quit"
        else:
            self._outcome, self._termination = "died", "died"
        self._finished = True

    def _environment_step(
        self,
        index: int,
        action: str,
        *,
        automatic: bool,
        decision_id: int,
        request_id: int | None,
    ) -> bool:
        result = self._env.step(index)
        if len(result) == 5:
            observation, reward, terminated, truncated, info = result
            done = bool(terminated or truncated)
        else:
            observation, reward, done, info = result
            truncated = bool(info.get("TimeLimit.truncated", False))
            terminated = bool(done and not truncated)
        self._obs = observation
        self._actions += 1
        self._episode_return += float(reward)
        self._update_stats()
        if done:
            self._finish(dict(info))
        elif self._actions >= self.max_primitive_actions:
            self._outcome, self._termination, self._finished = (
                "truncated", "environment_step_limit", True,
            )
        self._emit({
            "type": "primitive_action", "index": self._actions,
            "epoch_seconds": time.time(),
            "decision_id": decision_id, "request_id": request_id,
            "action": action, "key": int(self._env.unwrapped.actions[index]),
            "automatic": automatic, "reward": float(reward),
            "terminated": bool(terminated), "truncated": bool(truncated),
            "status": self._effective_status(), "message": self._message(),
            "public_observation_sha256": self._public_observation_sha256(),
            "info": {key: int(value) if hasattr(value, "__int__") else value
                     for key, value in dict(info).items()},
        })
        return self._finished

    def step(self, action: str, *, request_id: int | None = None) -> dict[str, Any]:
        if not self._started:
            raise RuntimeError("Call ./nh.sh reset before taking an action")
        if self._finished:
            raise RuntimeError("NetHack episode is already finished")
        if (
            action.strip().lower() == "confirm"
            and "unexplored (no travel path)" in self._message().lower()
        ):
            # NLE 0.9.0 can segfault when this impossible travel target is
            # confirmed. Rejecting it leaves the episode alive so the caller
            # can cancel the cursor with esc and fall back to ordinary walking.
            self._invalid_actions += 1
            self._emit({
                "type": "action_rejected",
                "epoch_seconds": time.time(),
                "request_id": request_id,
                "action": action,
                "reason": "travel target has no path",
            })
            raise ValueError(
                "refusing travel confirmation after NetHack reported no travel path"
            )
        normalized = action.strip().lower()
        status = self._status()
        recent_requests = [
            str(row.get("request", "")).strip().lower()
            for row in self._recent
        ]
        if (
            normalized in {"search", "wait", "s", "."}
            and "turns to flee" in self._message().lower()
            and int(status.get("hitpoints", 0)) > 0
            and 2 * int(status.get("hitpoints", 0))
            <= int(status.get("max_hitpoints", 0))
            and len(recent_requests) >= 4
            and all(
                prior in {"search", "wait", "s", "."}
                for prior in recent_requests[-4:]
            )
        ):
            # NLE 0.9.0 reproducibly segfaults on another passive turn in this
            # public state. Refuse the action before entering native code and
            # let the agent select movement, prayer, or an inventory action.
            self._invalid_actions += 1
            self._emit({
                "type": "action_rejected",
                "epoch_seconds": time.time(),
                "request_id": request_id,
                "action": action,
                "reason": "passive turn after repeated fleeing-monster waits",
            })
            raise ValueError(
                "refusing another passive turn after fleeing monsters; "
                "move, pray, or use an inventory action"
            )
        before = self._actions
        index = self._resolve_action(action)
        self._decision_count += 1
        decision_id = self._decision_count
        self._environment_step(
            index, action, automatic=False, decision_id=decision_id,
            request_id=request_id,
        )
        enter = self._value_to_index[13]
        for _ in range(100):
            if self._finished or not self._has_more():
                break
            self._environment_step(
                enter, "more", automatic=True, decision_id=decision_id,
                request_id=request_id,
            )
        row = {
            "index": decision_id, "kind": "step", "request": action,
            "request_id": request_id, "epoch_seconds": time.time(),
            "primitive_actions": self._actions - before,
        }
        self._recent.append(row)
        self._emit({"type": "agent_decision", **row, "metrics": self.metrics})
        return {**self.observe(), "executed": self._actions - before}

    def truncate(self, reason: str) -> None:
        if not self._finished:
            self._finished = True
            self._outcome = "truncated"
            self._termination = reason
            self._emit({
                "type": "episode_truncated", "reason": reason,
                "epoch_seconds": time.time(), "metrics": self.metrics,
            })

    def forfeit(self, reason: str) -> None:
        self._forfeit_error = reason
        self._finished = True
        self._outcome = "invalid"
        self._termination = "actor_forfeit"
        self._emit({
            "type": "actor_forfeit", "reason": reason,
            "epoch_seconds": time.time(), "metrics": self.metrics,
        })

    def record_model_decisions(self, decisions: int) -> None:
        self._model_decisions = int(decisions)

    def export_transcript(self, path: Path, *, episode_id: str) -> None:
        events: list[dict[str, Any]] = []
        if self.trace_path.is_file():
            for line in self.trace_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    events.append(json.loads(line))
        write_json(path, {
            "episode_id": episode_id, "environment": "NetHackChallenge-v0",
            "role": self.role, "outcome": self._outcome,
            "termination": self._termination, "metrics": self.metrics,
            "events": events,
        })

    def close(self) -> None:
        self._env.close()
