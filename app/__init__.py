
"""BMTC application package; load project configuration before submodules."""
from app.config import load_project_env

load_project_env()
