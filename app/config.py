"""Server-side settings for the approved OpenRouter configuration."""

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values
from pydantic import SecretStr

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
APPROVED_MODEL = "nvidia/nemotron-3.5-super-vl:free"
KEY_PATTERN = re.compile(r"sk-or-v1-[a-f0-9]{64}", re.IGNORECASE)


@dataclass(frozen=True)
class Settings:
    source: Path | None = None
    sheet: str | None = None
    api_key: SecretStr | None = None
    timeout: float = 45
    max_output_tokens: int = 768
    model_config_error: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        if env is None:
            try:
                local = dotenv_values(ROOT / ".env", encoding="utf-8-sig", interpolate=False)
            except (OSError, UnicodeError):
                LOGGER.warning("Could not read the project .env file. Using process environment variables.")
                local = {}
            env = {name: value for name, value in local.items() if value is not None}
            env = {**env, **os.environ}
        values = env
        source = values.get("TICKETS_PATH", "").strip()
        sheet = values.get("TICKETS_SHEET", "").strip()
        credential = values.get("OPENROUTER_API_KEY", "").strip()
        key = SecretStr(credential) if KEY_PATTERN.fullmatch(credential) else None
        error = "Set a valid OpenRouter key in the project .env file or process environment." if credential and not key else None
        if (values.get("LLM_PROVIDER", "openrouter") != "openrouter"
                or values.get("OPENROUTER_PRIMARY_MODEL", APPROVED_MODEL) != APPROVED_MODEL
                or values.get("OPENROUTER_FALLBACK_MODEL", "").strip()):
            error = "Use the approved Nemotron free model with the fallback setting blank."
        try:
            timeout = float(values.get("OPENROUTER_TIMEOUT_SECONDS", "45"))
            tokens = int(values.get("OPENROUTER_MAX_OUTPUT_TOKENS", "768"))
            if not 0 < timeout <= 45 or not 128 <= tokens <= 1024:
                raise ValueError
        except ValueError:
            timeout, tokens = 45, 768
            error = "Check the configured OpenRouter timeout and token limit."
        return cls(Path(source).expanduser() if source else None, sheet or None, key, timeout, tokens, error)
