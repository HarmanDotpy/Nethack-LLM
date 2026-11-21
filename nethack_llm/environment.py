from dataclasses import dataclass


@dataclass(frozen=True)
class EpisodeState:
    outcome: str | None
    termination: str | None
    actions: int
