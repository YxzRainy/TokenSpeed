"""Local, content-free estimates. These never enter native response accounting."""

from datetime import date, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class CloudEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    day: date
    session: str = Field(pattern=r"^[a-f0-9]{8}$")
    model: str | None = Field(default=None, pattern=r"^[\w./:-]{1,100}$")
    label: str | None = Field(default=None, max_length=50)
    turns: int = Field(ge=1, le=100000)
    failed: int = Field(default=0, ge=0, le=100000)
    messages: int = Field(ge=0, le=1000000)
    assistant: int = Field(ge=0, le=10**10)
    commands: int = Field(ge=0, le=10**10)
    truncated: bool = False


class CloudSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    as_of: datetime
    tokenizer: str = Field(pattern="^o200k_base$")
    sessions: list[CloudEstimate] = Field(max_length=3000)


def cloud_estimates(directory: Path) -> dict | None:
    path = directory / "cloud-estimates.json"
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            return None
        snapshot = CloudSnapshot.model_validate_json(path.read_bytes())
    except (OSError, ValidationError):
        return None
    seen = set()
    for row in snapshot.sessions:
        key = (row.day, row.session)
        if key in seen or row.failed > row.turns or row.day > snapshot.as_of.date():
            return None
        seen.add(key)
    return snapshot.model_dump(mode="json")
