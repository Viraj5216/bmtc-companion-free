import os
import importlib
import app

from app import config
from app.agent.runtime import AgentSettings


def test_project_root_env_loads_independent_of_cwd_and_preserves_process_values(tmp_path,monkeypatch):
    project=tmp_path/"project"
    elsewhere=tmp_path/"elsewhere"
    project.mkdir();elsewhere.mkdir()
    (project/".env").write_text("GEMINI_API_KEY=regression-test-only\nGEMINI_MODEL=test-model\n")
    monkeypatch.setattr(config,"PROJECT_ROOT",project)
    monkeypatch.chdir(elsewhere)
    monkeypatch.delenv("GEMINI_API_KEY",raising=False)
    monkeypatch.delenv("GEMINI_MODEL",raising=False)

    importlib.reload(app)  # application package bootstraps .env before submodules initialize
    settings=AgentSettings.from_env()
    assert settings.api_key=="regression-test-only"
    assert settings.model=="test-model"

    monkeypatch.setenv("GEMINI_API_KEY","process-provided-key")
    config.load_project_env()
    assert os.environ["GEMINI_API_KEY"]=="process-provided-key"

