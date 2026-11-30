# Centralizes project paths and UniVerse account settings from the environment.
import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
UNIVERSE_ACCOUNT = os.getenv("UNIVERSE_ACCOUNT", "DEMO")
ACCOUNT_ROOT = Path(os.environ.get("U2_ACCOUNT_ROOT", r"C:\U2ACCOUNT")) / UNIVERSE_ACCOUNT
AI_CHATBOT_DIR = PROJECT_ROOT / ".aichatbot"
INVENTORY_PATH = AI_CHATBOT_DIR / "inventory.json"
CATALOG_PATH = AI_CHATBOT_DIR / "catalog.sqlite3"
