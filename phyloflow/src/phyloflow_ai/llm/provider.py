from ..config import (
    GEMINI_API_ENDPOINT,
    GEMINI_API_KEY,
    LLM_PROVIDER,
    LLM_TEMPERATURE,
    MODEL_NAME,
    OLLAMA_API_ENDPOINT,
    OLLAMA_KEEP_ALIVE,
)
from .gemini_client import generate_gemini
from .ollama_client import generate_stream


def generate_text(
    prompt,
    label,
    *,
    max_output_tokens,
    context_size,
    json_mode=False,
    read_timeout=900,
    temperature=None,
):
    """Dispatch one builder request to the configured LLM provider."""
    effective_temperature = LLM_TEMPERATURE if temperature is None else float(temperature)
    if LLM_PROVIDER == "gemini":
        return generate_gemini(
            GEMINI_API_ENDPOINT,
            GEMINI_API_KEY,
            MODEL_NAME,
            prompt,
            label=label,
            max_output_tokens=max_output_tokens,
            temperature=effective_temperature,
            json_mode=json_mode,
            timeout=read_timeout,
        )
    if LLM_PROVIDER == "ollama":
        payload = {
            "model": MODEL_NAME,
            "prompt": prompt,
            "keep_alive": OLLAMA_KEEP_ALIVE,
            "options": {
                "temperature": effective_temperature,
                "num_ctx": context_size,
                "num_predict": max_output_tokens,
            },
        }
        if json_mode:
            payload["format"] = "json"
        return generate_stream(
            OLLAMA_API_ENDPOINT,
            payload,
            label=label,
            read_timeout=read_timeout,
        )
    raise ValueError(f"Unsupported LLM provider: {LLM_PROVIDER}")
