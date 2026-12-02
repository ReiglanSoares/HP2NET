import time
from urllib.parse import quote

import requests


class GeminiError(RuntimeError):
    pass


def generate_gemini(
    endpoint,
    api_key,
    model,
    prompt,
    *,
    label="LLM",
    max_output_tokens=4096,
    temperature=0.0,
    json_mode=False,
    timeout=900,
):
    """Generate text with Gemini's REST API.

    Unary generation is intentional for the first integration: it is simpler to
    diagnose and avoids coupling the builder to SDK-specific streaming events.
    """
    key = (api_key or "").strip()
    if not key or key == "COLE_SUA_CHAVE_GEMINI_AQUI":
        raise GeminiError(
            "Gemini API key is not configured. Replace "
            "COLE_SUA_CHAVE_GEMINI_AQUI in phyloflow/llm_config.ini."
        )
    if max_output_tokens <= 0:
        raise ValueError("max_output_tokens must be positive.")

    url = f"{endpoint}/models/{quote(model, safe='')}:generateContent"
    generation_config = {
        "temperature": float(temperature),
        "maxOutputTokens": int(max_output_tokens),
    }
    if json_mode:
        generation_config["responseMimeType"] = "application/json"
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": generation_config,
    }

    print(f"[{label}] Iniciando geracao com Gemini... Ctrl+C para cancelar.")
    started_at = time.monotonic()
    try:
        response = requests.post(
            url,
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json=payload,
            timeout=(30, timeout),
        )
    except requests.RequestException as error:
        raise GeminiError(f"Gemini request failed: {error}") from error

    if not response.ok:
        try:
            detail = response.json().get("error", {}).get("message", response.text)
        except ValueError:
            detail = response.text
        raise GeminiError(f"Gemini HTTP {response.status_code}: {detail}")

    data = response.json()
    candidates = data.get("candidates") or []
    if not candidates:
        feedback = data.get("promptFeedback") or {}
        raise GeminiError(f"Gemini returned no candidate. Feedback: {feedback}")
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
    if not text.strip():
        reason = candidates[0].get("finishReason", "unknown")
        raise GeminiError(f"Gemini returned an empty response (finishReason={reason}).")

    usage = data.get("usageMetadata") or {}
    elapsed = time.monotonic() - started_at
    print(f"[{label}] Geracao concluida em {elapsed:.2f}s.")
    if usage:
        print(
            f"[{label}] Tokens: entrada={usage.get('promptTokenCount', '?')} | "
            f"saida={usage.get('candidatesTokenCount', '?')} | "
            f"total={usage.get('totalTokenCount', '?')}"
        )
    return text
