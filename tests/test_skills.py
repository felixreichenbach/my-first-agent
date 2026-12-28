import pytest

from skills import SKILLS_DIR, load_skills, skill_tool, skills_index, with_skills
from tools import ToolError, build_registry


def write_skill(root, folder, name, description="Does a thing.", body="Step 1."):
    d = root / folder
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n{body}\n")


def test_load_skills_parses_frontmatter_and_body(tmp_path):
    write_skill(tmp_path, "a", "alpha", "Use for alpha.", "Do A.\nThen B.")
    skill = load_skills(tmp_path)["alpha"]
    assert skill.description == "Use for alpha."
    assert skill.body == "Do A.\nThen B."


def test_load_skills_empty_or_missing_dir(tmp_path):
    assert load_skills(tmp_path) == {}
    assert load_skills(tmp_path / "nope") == {}


@pytest.mark.parametrize("text", ["no frontmatter", "---\nname: x\n---\nbody", "---\ndescription: x\n---\nbody"])
def test_invalid_skill_file_is_rejected(tmp_path, text):
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "SKILL.md").write_text(text)
    with pytest.raises(ValueError):
        load_skills(tmp_path)


def test_duplicate_names_are_rejected(tmp_path):
    write_skill(tmp_path, "a", "same")
    write_skill(tmp_path, "b", "same")
    with pytest.raises(ValueError, match="duplicate"):
        load_skills(tmp_path)


def test_index_has_descriptions_but_not_bodies(tmp_path):
    write_skill(tmp_path, "a", "alpha", "Use for alpha.", "SECRET STEPS")
    index = skills_index(load_skills(tmp_path))
    assert "alpha: Use for alpha." in index and "SECRET STEPS" not in index
    assert skills_index({}) == ""


def test_load_skill_returns_body_and_rejects_unknown_names(tmp_path):
    write_skill(tmp_path, "a", "alpha", body="Do A.")
    tool = skill_tool(load_skills(tmp_path))
    assert tool.func("alpha") == "Do A."
    assert tool.definition()["input_schema"]["properties"]["name"]["enum"] == ["alpha"]
    with pytest.raises(ToolError, match="unknown skill"):
        tool.func("../../etc/passwd")


def test_with_skills_adds_tool_and_index_without_mutating_input(tmp_path):
    write_skill(tmp_path, "a", "alpha")
    registry = build_registry("http://tools")
    new_registry, system = with_skills(registry, "base", tmp_path)
    assert "load_skill" in new_registry and "load_skill" not in registry
    assert system.startswith("base") and "alpha" in system


def test_with_skills_is_a_no_op_without_skills(tmp_path):
    registry = build_registry("http://tools")
    assert with_skills(registry, "base", tmp_path) == (registry, "base")


def test_bundled_skills_are_valid():
    # Runs against the real skills/ folder when present (it is not mounted in the test container).
    if not SKILLS_DIR.exists():
        pytest.skip("skills/ not present")
    assert "research-note" in load_skills()
