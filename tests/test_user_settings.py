"""Tests for user settings (config.toml), generated MCP instructions/prompts and `alfredo init`."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alfredo.cli import app
from alfredo.config import DEFAULT_CIRCLES, AlfredoConfig, get_profile
from alfredo.mcp_server import build_instructions, create_mcp_server, dream_prompt, listen_prompt
from alfredo.security import clear_hitl_cache
from alfredo.user_settings import (
    UserSettings,
    load_user_settings,
    settings_path,
    write_user_settings,
)

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


@pytest.fixture()
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AlfredoConfig:
    home = tmp_path / ".alfredo"
    monkeypatch.setenv("ALFREDO_HOME", str(home))
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    monkeypatch.setenv("ALFREDO_DB_KEY", "test-secret-master-key-12345")
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "deny")
    clear_hitl_cache()
    return AlfredoConfig(home_dir=home, embedding_backend="hash")


def test_defaults_are_anonymous_english(cfg: AlfredoConfig) -> None:
    settings = load_user_settings(cfg)
    assert settings.user_name == "the user"
    assert settings.conversation_lang == "en"
    assert settings.storage_lang == "en"
    assert settings.circles == list(DEFAULT_CIRCLES)
    assert not settings.is_named


def test_roundtrip_with_quotes_and_unicode(cfg: AlfredoConfig) -> None:
    original = UserSettings(
        user_name='Zoë "Z" O\'Neil', conversation_lang="fr", storage_lang="en", circles=["pro", "café"]
    )
    path = write_user_settings(original, cfg)
    assert tomllib.loads(path.read_text(encoding="utf-8"))["user_name"] == 'Zoë "Z" O\'Neil'
    assert load_user_settings(cfg) == original


def test_invalid_circles_rejected(cfg: AlfredoConfig) -> None:
    settings_path(cfg).parent.mkdir(parents=True)
    settings_path(cfg).write_text('circles = "pro"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_user_settings(cfg)


def test_instructions_and_prompts_follow_settings() -> None:
    settings = UserSettings(user_name="Alice", conversation_lang="fr", storage_lang="en", circles=["pro", "lab"])
    text = build_instructions(get_profile("work"), settings)
    assert "Alice's encrypted local personal second brain" in text
    assert "Speak to the user in French" in text
    assert "lang='en'" in text

    listen = listen_prompt(settings, "")
    assert "Speak warmly and concisely in French" in listen
    assert "When Alice signals" in listen
    assert "Valid circles: pro, lab (default: pro)." in listen
    assert "request_user_input" in listen
    assert "numbered options" in listen

    dream = dream_prompt(UserSettings(storage_lang="de"))
    assert "German" in dream and "lang='de'" in dream

    anon = build_instructions(get_profile("personal"), UserSettings())
    assert "the user's encrypted local personal second brain" in anon
    assert "Speak to the user in English" in anon


def test_mcp_server_reads_config(cfg: AlfredoConfig) -> None:
    write_user_settings(UserSettings(user_name="Bob", conversation_lang="es"), cfg)
    server = create_mcp_server(profile_name="work", config=cfg)
    assert "Bob's encrypted" in server.instructions
    assert "Spanish" in server.instructions


def test_init_writes_config_from_flags(cfg: AlfredoConfig) -> None:
    result = CliRunner().invoke(
        app,
        ["init", "--name", "Alice", "--conversation-lang", "FR", "--storage-lang", "en", "--no-interactive"],
    )
    assert result.exit_code == 0, result.output
    data = tomllib.loads(settings_path(cfg).read_text(encoding="utf-8"))
    assert data == {
        "user_name": "Alice",
        "conversation_lang": "fr",
        "storage_lang": "en",
        "circles": list(DEFAULT_CIRCLES),
    }
    # Re-running without flags keeps existing values.
    again = CliRunner().invoke(app, ["init", "--no-interactive"])
    assert again.exit_code == 0, again.output
    assert load_user_settings(cfg).user_name == "Alice"


def test_init_interactive_prompts(
    cfg: AlfredoConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The guided init detects clients: keep it away from the real HOME and PATH.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    # name, conversation lang, storage lang, circles, default circle, remote circles (keep),
    # embeddings (keep current)
    result = CliRunner().invoke(app, ["init", "--interactive"], input="Carol\nit\n\n\n\n\nskip\n")
    assert result.exit_code == 0, result.output
    settings = load_user_settings(cfg)
    assert (settings.user_name, settings.conversation_lang, settings.storage_lang) == ("Carol", "it", "en")


@pytest.mark.parametrize("skill", ["alfredo-listen", "alfredo-dream"])
def test_skills_do_not_hardcode_name_or_language(skill: str) -> None:
    text = (SKILLS_DIR / skill / "SKILL.md").read_text(encoding="utf-8")
    assert "Speak in French" not in text
    assert "memory_get_profile" in text
    assert "«" not in text
    assert "\u2014" not in text
