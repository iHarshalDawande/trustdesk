import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT_DIR / "data"
KB_DIR = DATA_DIR / "knowledge_base"
STATIC_DIR = ROOT_DIR / "static"

DB_FILE = os.getenv("TRUSTDESK_DB", str(ROOT_DIR / "trustdesk.db"))
LLM_PROVIDER = os.getenv("TRUSTDESK_LLM_PROVIDER", "deterministic").lower()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
PROMPT_VERSION = "v1.0.0"

# Demo authentication tokens for local & portfolio demonstrations.
# Can be overridden via environment variables.
DEMO_USERS = {
    os.getenv("TRUSTDESK_AGENT_TOKEN", "trustdesk-agent-token"): {
        "user_id": "agent_01",
        "name": "Maya Support",
        "role": "support_agent",
    },
    os.getenv("TRUSTDESK_MANAGER_TOKEN", "trustdesk-manager-token"): {
        "user_id": "mgr_01",
        "name": "Rohan Manager",
        "role": "support_manager",
    },
    os.getenv("TRUSTDESK_ADMIN_TOKEN", "trustdesk-admin-token"): {
        "user_id": "admin_01",
        "name": "Harshal Admin",
        "role": "admin",
    },
}

DEMO_PASSWORDS = {
    "agent": os.getenv("TRUSTDESK_AGENT_TOKEN", "trustdesk-agent-token"),
    "manager": os.getenv("TRUSTDESK_MANAGER_TOKEN", "trustdesk-manager-token"),
    "admin": os.getenv("TRUSTDESK_ADMIN_TOKEN", "trustdesk-admin-token"),
}
