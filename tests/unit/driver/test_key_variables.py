"""Key variables: the names a run declares, where their values are looked for, and how a run directory names
them again."""

import os

import pytest

from rgym import manifest
from rgym.driver import compose as compose_mod, dotenv
from rgym.driver.episode import Episode, EpisodeError
from rgym.manifest import ManifestError


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """A `.env` in the current folder, loaded as the command line loads it; the test's shell holds none of
    the names."""
    names = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "BRAVE_API_KEY", "RGYM_UPSTREAM_OPENAI_API_KEY",
             "RGYM_UPSTREAM_ANTHROPIC_API_KEY", "RGYM_UPSTREAM_BRAVE_API_KEY", "RGYM_DATA_ROOT", "OTHER_TOOL")
    for n in names:
        monkeypatch.setenv(n, "")               # restored after the test, whatever load() sets
        monkeypatch.delenv(n)
    monkeypatch.setattr(dotenv, "_file", {})
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text('export RGYM_UPSTREAM_OPENAI_API_KEY="sk-own"\nOPENAI_API_KEY=sk-file\n'
                                   "ANTHROPIC_API_KEY=sk-ant-file\nRGYM_DATA_ROOT=/data\n# a comment\nOTHER_TOOL=x\n")
    return dotenv.load()


def test_env_file_of_the_current_folder_and_the_lookup_order(env_file, monkeypatch):
    # only rgym's own variables are set from the file; a key variable is looked up by name
    assert sorted(env_file) == ["RGYM_DATA_ROOT", "RGYM_UPSTREAM_OPENAI_API_KEY"]
    assert os.environ["RGYM_DATA_ROOT"] == "/data" and "OTHER_TOOL" not in os.environ
    assert "ANTHROPIC_API_KEY" not in os.environ and dotenv.key("ANTHROPIC_API_KEY") == "sk-ant-file"
    assert dotenv.key("OPENAI_API_KEY") == "sk-own"                 # the override, before the name itself
    monkeypatch.setenv("OPENAI_API_KEY", "sk-shell")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-shell")
    assert (dotenv.key("OPENAI_API_KEY"), dotenv.key("ANTHROPIC_API_KEY")) == ("sk-own", "sk-ant-shell")
    monkeypatch.setenv("RGYM_UPSTREAM_ANTHROPIC_API_KEY", "sk-ant-own")
    assert dotenv.key("ANTHROPIC_API_KEY") == "sk-ant-own"
    assert dotenv.key("BRAVE_API_KEY") == ""
    # a mapping given stands alone: the file is not consulted
    assert dotenv.key("ANTHROPIC_API_KEY", {}) == "" and dotenv.key("K", {"RGYM_UPSTREAM_K": "a", "K": "b"}) == "a"


def test_a_provider_s_usual_variable_name_is_a_key_variable(smoke, load):
    smoke.world["providers"]["mock"]["key"] = {"env": "OPENAI_API_KEY"}
    cfg = smoke("sim")
    assert load(cfg, env={"OPENAI_API_KEY": "k"}).key_envs == ("OPENAI_API_KEY",)
    assert load(cfg, env={"RGYM_UPSTREAM_OPENAI_API_KEY": "k"}).key_envs == ("OPENAI_API_KEY",)
    with pytest.raises(ManifestError, match=r"OPENAI_API_KEY is not set .*\.env"):    # and where to put it
        load(cfg, env={"OPENAI_API_KEY": ""})


def test_a_run_directory_names_its_key_variables_in_the_gate_file(smoke, tmp_path, monkeypatch):
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    monkeypatch.setattr(dotenv, "_file", {})
    monkeypatch.setenv("OPENAI_API_KEY", "sk-other-tools")
    monkeypatch.setenv("RGYM_UPSTREAM_OPENAI_API_KEY", "sk-own")
    smoke.world["providers"]["mock"]["key"] = {"env": "OPENAI_API_KEY"}
    made = smoke.create(smoke("sim"), tmp_path / "runs")
    text = (made.dir / "docker-compose.yaml").read_text()
    assert 'OPENAI_API_KEY: "${OPENAI_API_KEY}"' in text and "sk-own" not in text      # the name, never the value
    again = Episode.open(made.name, runs_dir=tmp_path / "runs")
    assert again._compose.key_envs == ("OPENAI_API_KEY",)
    assert again._compose.env(for_up=True)["OPENAI_API_KEY"] == "sk-own"    # what `docker compose` interpolates
    monkeypatch.delenv("RGYM_UPSTREAM_OPENAI_API_KEY")
    monkeypatch.delenv("OPENAI_API_KEY")
    assert "OPENAI_API_KEY" not in again._compose.env(for_up=True) and again._compose.env()["OPENAI_API_KEY"] == "unset"
    assert manifest.gate_key_envs({"routes": [{"key_env": "A", "key_headers": [{"header": "H", "key_env": "B"}]}],
                                   "environments": [{"credentials": [{"key_env": "C"}, {"key_env": "A"}]}]}) \
        == ("A", "B", "C")
    (made.dir / "gate.yaml").write_text("routes: [unclosed\n")          # a gate file that is not YAML
    with pytest.raises(EpisodeError, match="not a run directory"):
        Episode.open(made.name, runs_dir=tmp_path / "runs")
