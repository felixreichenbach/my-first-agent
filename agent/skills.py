"""Skills: instruction bundles the model loads on demand through the load_skill tool.

Each skill is a folder `skills/<name>/SKILL.md`: a small frontmatter block (name,
description) followed by the instructions. Only the names and descriptions go into the
system prompt; the full text is returned when the model calls load_skill.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tools import Tool, ToolError, truncate

SKILLS_DIR = Path(__file__).parent / "skills"


@dataclass
class Skill:
    name: str
    description: str
    body: str


def _parse(path: Path) -> Skill:
    """SKILL.md = '---', 'name:' and 'description:' lines, '---', then the instructions."""
    parts = path.read_text(encoding="utf-8").split("---", 2)
    if len(parts) != 3 or parts[0].strip():
        raise ValueError(f"{path}: expected frontmatter between '---' lines at the top")
    meta = {}
    for line in parts[1].strip().splitlines():
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip()] = value.strip()
    if not meta.get("name") or not meta.get("description"):
        raise ValueError(f"{path}: frontmatter needs both 'name' and 'description'")
    return Skill(meta["name"], meta["description"], parts[2].strip())


def load_skills(root: Path = SKILLS_DIR) -> dict[str, Skill]:
    skills: dict[str, Skill] = {}
    for path in sorted(root.glob("*/SKILL.md")):
        skill = _parse(path)
        if skill.name in skills:
            raise ValueError(f"duplicate skill name {skill.name!r}")
        skills[skill.name] = skill
    return skills


def skills_index(skills: dict[str, Skill]) -> str:
    """Text appended to the system prompt: names and descriptions only, never the bodies."""
    if not skills:
        return ""
    lines = "\n".join(f"- {s.name}: {s.description}" for s in skills.values())
    return ("\n\nYou have skills: step-by-step instructions for specific tasks. "
            "If one matches the task, call load_skill first and follow it.\n" + lines)


def skill_tool(skills: dict[str, Skill]) -> Tool:
    def load_skill(name: str) -> str:
        # The model picks a key from a fixed set; it never supplies a path.
        if name not in skills:
            raise ToolError(f"unknown skill {name!r}; available: {', '.join(skills)}")
        return truncate(skills[name].body)

    return Tool(
        "load_skill",
        "Load the full instructions of a skill by name.",
        {"type": "object",
         "properties": {"name": {"type": "string", "enum": list(skills)}},
         "required": ["name"]},
        load_skill,
    )


def with_skills(registry: dict[str, Tool], system: str,
                root: Path = SKILLS_DIR) -> tuple[dict[str, Tool], str]:
    """Add load_skill and the skills index, if any skills exist. Otherwise change nothing."""
    skills = load_skills(root)
    if not skills:
        return registry, system
    return {**registry, "load_skill": skill_tool(skills)}, system + skills_index(skills)
