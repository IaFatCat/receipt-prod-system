"""Versioned prompts: prompts/system.yaml and prompts/tools/<name>.yaml."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel

from .config import ROOT

PROMPTS_DIR = ROOT / "prompts"


class PromptDoc(BaseModel):
    name: str
    version: str
    text: str


@lru_cache(maxsize=None)
def system_prompt(directory: Path = PROMPTS_DIR) -> PromptDoc:
    d = yaml.safe_load((directory / "system.yaml").read_text(encoding="utf-8"))
    return PromptDoc(name="system", version=d["version"], text=d["text"].strip())


@lru_cache(maxsize=None)
def tool_description(name: str, directory: Path = PROMPTS_DIR) -> PromptDoc:
    d = yaml.safe_load((directory / "tools" / f"{name}.yaml").read_text(encoding="utf-8"))
    return PromptDoc(name=name, version=d["version"], text=d["description"].strip())


def prompt_versions(directory: Path = PROMPTS_DIR) -> dict[str, str]:
    out = {"system": system_prompt(directory).version}
    for p in sorted((directory / "tools").glob("*.yaml")):
        out[p.stem] = tool_description(p.stem, directory).version
    g = directory / "grounding.yaml"
    if g.exists():
        out["grounding"] = str(yaml.safe_load(g.read_text(encoding="utf-8"))["version"])
    return out
