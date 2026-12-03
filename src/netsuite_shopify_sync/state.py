"""Local state file: what has been synced, and where each step's cursor is."""

import json
import os
from pathlib import Path


class StateError(Exception):
    pass


def empty_state() -> dict:
    return {"orders": {}, "fulfillments": {}, "cursors": {}}


def load_state(path: str | Path) -> dict:
    path = Path(path)
    if not path.exists():
        return empty_state()
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise StateError(f"state file {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise StateError(f"state file {path} does not contain a JSON object")
    state = empty_state()
    state.update(data)
    return state


def save_state(path: str | Path, state: dict) -> None:
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)
