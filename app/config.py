"""Project-root environment loading shared by local app entry points."""
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_project_env(project_root: str | Path | None = None) -> bool:
    """Load the project .env without overriding variables supplied by the process."""
    env_path = Path(project_root or PROJECT_ROOT).resolve() / ".env"
    return load_dotenv(dotenv_path=env_path, override=False)
