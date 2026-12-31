"""Where the system prompt comes from."""
import pytest

import main


def test_default_comes_from_the_bundled_file(monkeypatch):
    monkeypatch.delenv("SYSTEM_PROMPT_FILE", raising=False)
    assert main.load_system_prompt() == main.PROMPT_FILE.read_text().strip()
    assert main.load_system_prompt()  # the shipped prompt is never empty; its wording is free to change


def test_a_file_can_be_pointed_to(monkeypatch, tmp_path):
    path = tmp_path / "p.md"
    path.write_text("Line one.\nLine two.\n")
    monkeypatch.setenv("SYSTEM_PROMPT_FILE", str(path))
    assert main.load_system_prompt() == "Line one.\nLine two."          # multi-line, trimmed


@pytest.mark.parametrize("content", [None, "  \n"])
def test_a_missing_or_empty_file_is_a_clear_error(monkeypatch, tmp_path, content):
    path = tmp_path / "p.md"
    if content is not None:
        path.write_text(content)
    monkeypatch.setenv("SYSTEM_PROMPT_FILE", str(path))
    with pytest.raises(RuntimeError, match="system prompt file"):
        main.load_system_prompt()


def test_the_inline_variable_is_gone(monkeypatch):
    monkeypatch.delenv("SYSTEM_PROMPT_FILE", raising=False)
    monkeypatch.setenv("SYSTEM_PROMPT", "ignored")
    assert main.load_system_prompt() == main.PROMPT_FILE.read_text().strip()
