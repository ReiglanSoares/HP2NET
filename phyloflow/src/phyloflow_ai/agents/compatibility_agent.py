
import json
import urllib.request
import urllib.error


class CompatibilityAgentError(RuntimeError):
    pass


def create_ollama_resolver(
    model,
    base_url="http://localhost:11434",
    timeout=180
):
    if not isinstance(model, str) or not model.strip():
        raise ValueError("An Ollama model name is required.")

    endpoint = base_url.rstrip("/") + "/api/chat"

    def resolve(gap, feedback=None):
        prompt = {
            "task": (
                "Resolve a scientific workflow artifact incompatibility. "
                "Propose the minimum sequence of transformations required."
            ),
            "incompatibility": gap,
            "previous_validation_errors": feedback or [],
            "requirements": [
                "Return only valid JSON.",
                "Do not assume that two formats are compatible.",
                "Do not invent existing tools or applications.",
                "A proposed new component must be identified as an operator.",
                "Every component must declare its exact input_format "
                "and output_format.",
                "The first component must accept the producer output format.",
                "Each subsequent component must accept the previous "
                "component output format.",
                "The final component must produce the consumer input format.",
                "If no scientifically defensible transformation can be "
                "proposed, return an empty components list.",
                "Include a concise scientific rationale for each component."
            ],
            "expected_output": {
                "components": [
                    {
                        "name": "component_name",
                        "kind": "operator",
                        "input_format": "input_format",
                        "output_format": "output_format",
                        "rationale": "scientific rationale"
                    }
                ]
            }
        }

        payload = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a scientific workflow compatibility "
                        "specialist. Return only JSON, without Markdown."
                    )
                },
                {
                    "role": "user",
                    "content": json.dumps(prompt, ensure_ascii=False)
                }
            ],
            "stream": False,
            "format": "json"
        }

        request = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST"
        )

        try:
            with urllib.request.urlopen(
                request,
                timeout=timeout
            ) as response:
                result = json.loads(response.read().decode("utf-8"))

        except (urllib.error.URLError, TimeoutError) as error:
            raise CompatibilityAgentError(
                f"Could not communicate with Ollama: {error}"
            ) from error

        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise CompatibilityAgentError(
                f"Invalid response from Ollama: {error}"
            ) from error

        content = result.get("message", {}).get("content")

        if not isinstance(content, str):
            raise CompatibilityAgentError(
                "Ollama returned no message content."
            )

        try:
            proposal = json.loads(content)
        except json.JSONDecodeError as error:
            raise CompatibilityAgentError(
                "Ollama did not return valid JSON."
            ) from error

        components = proposal.get("components")

        if not isinstance(components, list):
            raise CompatibilityAgentError(
                "Ollama response must contain a components list."
            )

        return components

    return resolve

