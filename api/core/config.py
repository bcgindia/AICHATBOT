# Centralizes project paths and UniVerse account settings from the environment.
import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
UNIVERSE_ACCOUNT = os.getenv("UNIVERSE_ACCOUNT", "").strip()


def configured_account_root() -> Path:
    account_root = os.environ.get("U2_ACCOUNT_ROOT", "").strip()
    if account_root:
        root = Path(account_root).expanduser()
        configured_account = os.environ.get("UNIVERSE_ACCOUNT", "").strip()
        if configured_account:
            return root / configured_account
        return root

    account_path = os.environ.get("UNIVERSE_ACCOUNT_PATH", "").strip()
    if account_path:
        return Path(account_path).expanduser()

    return PROJECT_ROOT / ".aichatbot" / "account"


ACCOUNT_ROOT = configured_account_root()


def source_roots() -> list[Path]:
    """Return configured source roots without replacing the existing account-root default."""
    roots: list[Path] = []
    configured = os.environ.get("U2_SOURCE_ROOTS", "").strip()
    candidates = [
        Path(item.strip())
        for item in configured.replace(";", os.pathsep).split(os.pathsep)
        if item.strip()
    ] if configured else []
    candidates.insert(0, configured_account_root())
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        if resolved not in roots:
            roots.append(resolved)
    return roots


AI_CHATBOT_DIR = PROJECT_ROOT / ".aichatbot"
INVENTORY_PATH = AI_CHATBOT_DIR / "inventory.json"
CATALOG_PATH = AI_CHATBOT_DIR / "catalog.sqlite3"
