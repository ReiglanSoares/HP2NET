
import json

from ..llm import GenerationCancelled, generate_stream
from ..config import MODEL_NAME, OLLAMA_API_ENDPOINT


def run_agent1_planner(
    user_prompt,
    original_knowledge,
    requested_tools,
    project_name="the target project",
):
    available_tools = original_knowledge.get("tools", {})

    if not isinstance(available_tools, dict) or not available_tools:
        print("[AGENT 1 ERROR] No registered tools are available in the knowledge base.")
        return {"goal": "", "steps": []}

    requested_tools = [
        tool for tool in requested_tools
        if isinstance(tool, str) and tool.strip()
    ]

    if requested_tools:
        planning_instructions = (
            "The user explicitly named one or more tools.\n"
            "Preserve the first and last explicitly requested tools.\n"
            "If they are not directly connected, insert only intermediate "
            "tools that are registered in the knowledge base and whose "
            "interfaces support the requested sequence.\n"
            "Do not replace the requested endpoints.\n"
            "Do not add tools before the first or after the last requested tool.\n"
            "If only one tool was explicitly requested, keep that tool as "
            "the only step unless an intermediate tool is strictly required "
            "to satisfy the scientific objective.\n"
            "If no valid intermediate path exists, return the explicitly "
            "requested tools in their original order.\n"
        )
    else:
        planning_instructions = (
            "The user did not explicitly name any tools.\n"
            "Identify the scientific objective from the user's request.\n"
            "Select the most appropriate registered tools to accomplish "
            "that objective.\n"
            "You may select one or more tools and establish their execution "
            "order based on their scientific purpose and documented "
            "input/output interfaces.\n"
            "Do not assume that a tool exists unless it is listed in the "
            "available project knowledge.\n"
            "Do not invent tools, applications, operators, or capabilities.\n"
            "Prefer the shortest scientifically valid workflow that "
            "addresses the request.\n"
        )

    system_prompt = (
        f"You are an expert scientific workflow planner for {project_name}.\n"
        "Translate the user's scientific request into an ordered sequence "
        "of registered project tools.\n\n"
        f"EXPLICITLY REQUESTED TOOLS: {json.dumps(requested_tools)}\n\n"
        "PLANNING INSTRUCTIONS:\n"
        f"{planning_instructions}\n"
        "HARD CONSTRAINTS:\n"
        "1. Every item in 'steps' must exactly match a tool name in the "
        "available project knowledge.\n"
        "2. Never create or rename tools.\n"
        "3. Use the scientific purpose and documented interfaces of tools "
        "to determine their order.\n"
        "4. Do not include explanatory text inside the 'steps' list.\n"
        "5. Return a non-empty sequence only when the request can be "
        "addressed by the available tools.\n"
        "6. If the request cannot be addressed, return an empty 'steps' list "
        "and explain the limitation in 'goal'.\n\n"
        "AVAILABLE PROJECT KNOWLEDGE:\n"
        f"{json.dumps(original_knowledge, indent=2)}\n\n"
        "OUTPUT FORMAT:\n"
        "Return a JSON object with exactly these keys:\n"
        "- 'goal': a concise description of the intended scientific workflow.\n"
        "- 'steps': an ordered list of registered tool names.\n"
    )

    payload = {
        "model": MODEL_NAME,
        "prompt": (
            f"System: {system_prompt}\n"
            f"User request: {user_prompt}"
        ),
        "format": "json",
        "stream": False,
        "options": {
            "temperature": 0.0,
            "num_ctx": 4096,
            "num_predict": 512,
        },
    }

    try:
        raw_text = generate_stream(
            OLLAMA_API_ENDPOINT,
            payload,
            label="Agent 1",
        ).strip()

        result = json.loads(raw_text)

        if not isinstance(result, dict):
            raise ValueError("Agent 1 did not return a JSON object.")

        goal = result.get("goal", "")
        steps = result.get("steps", [])

        if not isinstance(goal, str):
            goal = ""

        if not isinstance(steps, list):
            raise ValueError("Agent 1 returned an invalid 'steps' field.")

        if not all(
            isinstance(step, str) and step.strip()
            for step in steps
        ):
            raise ValueError(
                "Agent 1 returned invalid or empty tool names."
            )

        available_names = set(available_tools)

        unknown_tools = [
            step for step in steps
            if step not in available_names
        ]

        if unknown_tools:
            raise ValueError(
                "Agent 1 proposed tools not registered in the original "
                f"knowledge base: {unknown_tools}"
            )

        if requested_tools and steps:
            if steps[0] != requested_tools[0]:
                raise ValueError(
                    "Agent 1 changed the first explicitly requested tool."
                )

            if steps[-1] != requested_tools[-1]:
                raise ValueError(
                    "Agent 1 changed the last explicitly requested tool."
                )

        return {
            "goal": goal,
            "steps": steps,
        }

    except GenerationCancelled:
        raise

    except Exception as error:
        print(
            f"[AGENT 1 ERROR] Planning, communication, or parsing failure: "
            f"{error}"
        )
        return {
            "goal": "",
            "steps": [],
        }
