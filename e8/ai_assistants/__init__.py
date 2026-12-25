"""E8-024: AI assistants pages – connect an assistant over MCP, see and revoke connections."""

from flask import Blueprint

# Templates live in app/templates/e8_ai/: the Tailwind build (and the Docker frontend stage)
# only scans app/templates, so classes used only in e8/ templates would not ship.
e8_ai_assistants_bp = Blueprint("e8_ai_assistants", __name__)

from e8.ai_assistants import routes  # noqa: E402,F401
