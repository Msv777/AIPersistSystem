"""Per-machine map from a real workspace path to the archive folder name."""

import json
from pathlib import Path


def merge_workspace_index(root: Path, machine: str, mapping: dict[str, str]) -> Path:
    """Add mappings without dropping entries written by another collector."""
    target = root / "02_storage" / "index" / f"{machine}.projects.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, str] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            existing = {str(key): str(value) for key, value in loaded.items()}
    existing.update(mapping)
    text = json.dumps(existing, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    target.write_text(text, encoding="utf-8", newline="\n")
    return target
