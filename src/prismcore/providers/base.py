"""The reply contract shared by every provider."""

from dataclasses import dataclass, field


@dataclass
class Reply:
    body: dict | None = None
    turns: list = field(default_factory=list)
    error: str = ""
    refused: bool = False
    violation: bool = False
    diagnostic: str = ""
    duration: float = 1.0
