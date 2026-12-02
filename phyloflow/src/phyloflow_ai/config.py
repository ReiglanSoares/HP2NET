import configparser
import os
from pathlib import Path


DEFAULTS = {
    "provider": "ollama",
    "endpoint": "http://127.0.0.1:11434/api/generate",
    "model": "llama3.1:8b",
    "num_ctx": "16384",
    "num_predict": "3072",
    "keep_alive": "30m",
    "api_key": "",
    "temperature": "0.0",
    "repair_temperature": "0.1",
}
DEFAULT_PROFILE = "local"


def _configuration_path():
    explicit = os.getenv("PHYLOFLOW_AI_CONFIG")
    candidates = [
        Path(explicit).expanduser() if explicit else None,
        Path.cwd() / "llm_config.ini",
        Path.cwd() / "phyloflow" / "llm_config.ini",
        Path(__file__).resolve().parents[2] / "llm_config.ini",
    ]
    return next((path.resolve() for path in candidates if path and path.is_file()), None)


def _load_file_configuration():
    values = dict(DEFAULTS)
    path = _configuration_path()
    if path is None:
        values["profile"] = os.getenv("PHYLOFLOW_AI_PROFILE", DEFAULT_PROFILE).lower()
        return values, None
    parser = configparser.ConfigParser()
    parser.read(path, encoding="utf-8")
    provider = os.getenv(
        "PHYLOFLOW_AI_PROVIDER",
        parser.get("llm", "provider", fallback="ollama").strip(),
    ).lower()
    if provider not in {"ollama", "gemini"}:
        raise ValueError(
            f"Unsupported LLM provider '{provider}' in {path}; use ollama or gemini."
        )
    values["provider"] = provider
    requested_profile = os.getenv(
        "PHYLOFLOW_AI_PROFILE",
        parser.get("llm", "profile", fallback=DEFAULT_PROFILE).strip(),
    ).lower()
    if provider == "ollama" and requested_profile not in {"local", "cluster"}:
        raise ValueError(
            f"Unsupported LLM profile '{requested_profile}' in {path}; use local or cluster."
        )
    profile_section = f"ollama.{requested_profile}"
    if provider == "gemini":
        section = "gemini"
    else:
        section = profile_section if parser.has_section(profile_section) else "ollama"
    if not parser.has_section(section):
        raise ValueError(
            f"Missing [{section}] section in LLM configuration: {path}"
        )
    for key in values:
        if key == "provider":
            continue
        configured = parser.get(section, key, fallback="").strip()
        if configured:
            values[key] = configured
    values["profile"] = requested_profile
    return values, path


_FILE_CONFIG, LLM_CONFIG_PATH = _load_file_configuration()
LLM_PROFILE = _FILE_CONFIG.get("profile", DEFAULT_PROFILE)
LLM_PROVIDER = os.getenv("PHYLOFLOW_AI_PROVIDER", _FILE_CONFIG["provider"]).lower()

OLLAMA_API_ENDPOINT = os.getenv(
    "PHYLOFLOW_AI_OLLAMA_ENDPOINT",
    os.getenv("WORKFLOW_AI_OLLAMA_ENDPOINT", _FILE_CONFIG["endpoint"]),
)
MODEL_NAME = os.getenv(
    "PHYLOFLOW_AI_MODEL",
    os.getenv("WORKFLOW_AI_MODEL", _FILE_CONFIG["model"]),
)
LLM_CONTEXT_SIZE = int(os.getenv("PHYLOFLOW_AI_NUM_CTX", _FILE_CONFIG["num_ctx"]))
LLM_MAX_OUTPUT_TOKENS = int(
    os.getenv("PHYLOFLOW_AI_NUM_PREDICT", _FILE_CONFIG["num_predict"])
)
OLLAMA_KEEP_ALIVE = os.getenv("PHYLOFLOW_AI_KEEP_ALIVE", _FILE_CONFIG["keep_alive"])
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", _FILE_CONFIG.get("api_key", "")).strip()
GEMINI_API_ENDPOINT = os.getenv(
    "PHYLOFLOW_AI_GEMINI_ENDPOINT", _FILE_CONFIG["endpoint"]
).rstrip("/")
LLM_TEMPERATURE = float(
    os.getenv("PHYLOFLOW_AI_TEMPERATURE", _FILE_CONFIG.get("temperature", "0.0"))
)
LLM_REPAIR_TEMPERATURE = float(
    os.getenv(
        "PHYLOFLOW_AI_REPAIR_TEMPERATURE",
        _FILE_CONFIG.get("repair_temperature", "0.1"),
    )
)
