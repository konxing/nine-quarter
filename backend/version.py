"""Release version loaded from the repository-root VERSION file."""
from pathlib import Path


def app_version() -> str:
    version_file = Path(__file__).resolve().parent.parent / "VERSION"
    return version_file.read_text(encoding="utf-8").strip()


APP_VERSION: str = app_version()
