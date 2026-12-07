import pytest

from phyloflow_ai.engine.workflow_builder import (
    build_workflow,
    validate_workflow,
    WorkflowValidationError
)

def test_build_workflow_topological_order():
    workflow = {
        "name": "test_workflow",
        "initial_inputs": ["alignment.nex"],
        "steps": [
            {
                "id": "step2",
                "kind": "operator",
                "name": "convert_trees",
                "inputs": {"input_file": "trees.t"},
                "outputs": {"output_file": "trees.nex"}
            },
            {
                "id": "step1",
                "kind": "hp2net_app",
                "name": "mrbayes",
                "inputs": {"input_file": "alignment.nex"},
                "outputs": {"tree_samples": "trees.t"}
            }
        ]
    }
    result = build_workflow(workflow)
    assert [step["id"] for step in result["steps"]] == [
        "step1",
        "step2"
    ]
    assert result["steps"][1]["dependencies"] == ["step1"]

def test_missing_artifact_producer():
    workflow = {
        "name": "test_workflow",
        "initial_inputs": [],
        "steps": [
            {
                "id": "step1",
                "kind": "operator",
                "name": "convert_trees",
                "inputs": {"input_file": "missing.t"},
                "outputs": {"output_file": "trees.nex"}
            }
        ]
    }
    errors = validate_workflow(workflow)
    assert any("no producer" in error for error in errors)

def test_duplicate_artifact_producers():
    workflow = {
        "name": "test_workflow",
        "initial_inputs": [],
        "steps": [
            {
                "id": "step1",
                "kind": "operator",
                "name": "operation_a",
                "inputs": {},
                "outputs": {"output": "result.txt"}
            },
            {
                "id": "step2",
                "kind": "operator",
                "name": "operation_b",
                "inputs": {},
                "outputs": {"output": "result.txt"}
            }
        ]
    }
    errors = validate_workflow(workflow)
    assert any("multiple producers" in error for error in errors)

def test_dependency_cycle():
    workflow = {
        "name": "test_workflow",
        "initial_inputs": [],
        "steps": [
            {
                "id": "step1",
                "kind": "operator",
                "name": "operation_a",
                "inputs": {"input": "b.txt"},
                "outputs": {"output": "a.txt"}
            },
            {
                "id": "step2",
                "kind": "operator",
                "name": "operation_b",
                "inputs": {"input": "a.txt"},
                "outputs": {"output": "b.txt"}
            }
        ]
    }
    with pytest.raises(WorkflowValidationError):
        build_workflow(workflow)

def test_unknown_hp2net_application():
    workflow = {
        "name": "test_workflow",
        "initial_inputs": ["input.txt"],
        "steps": [
            {
                "id": "step1",
                "kind": "hp2net_app",
                "name": "unknown_app",
                "inputs": {"input": "input.txt"},
                "outputs": {"output": "result.txt"}
            }
        ]
    }
    errors = validate_workflow(
        workflow,
        available_apps={"mrbayes"}
    )
    assert any("Unknown HP2Net application" in error for error in errors)

def test_invalid_step_kind():
    workflow = {
        "name": "test_workflow",
        "initial_inputs": ["input.txt"],
        "steps": [
            {
                "id": "step1",
                "kind": [],
                "name": "operation",
                "inputs": {"input": "input.txt"},
                "outputs": {"output": "result.txt"}
            }
        ]
    }
    errors = validate_workflow(workflow)
    assert any("invalid kind" in error for error in errors)