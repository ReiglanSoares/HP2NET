from phyloflow_ai.engine.operator_validation import validate_operator

def test_valid_python_operator():
    spec = {
        "name": "convert_trees",
        "kind": "python",
        "inputs": ["input_file"],
        "outputs": ["output_file"]
    }
    source = """
def convert_trees(input_file, output_file):
    return output_file
"""
    assert validate_operator(source, spec) == []

def test_missing_input():
    spec = {
        "name": "convert_trees",
        "kind": "python",
        "inputs": ["input_file"],
        "outputs": ["output_file"]
    }
    source = """
def convert_trees(source, output_file):
    return output_file
"""
    errors = validate_operator(source, spec)
    assert any("inputs are missing" in error for error in errors)

def test_missing_output():
    spec = {
        "name": "convert_trees",
        "kind": "python",
        "inputs": ["input_file"],
        "outputs": ["output_file"]
    }
    source = """
def convert_trees(input_file):
    return input_file
"""
    errors = validate_operator(source, spec)
    assert any("outputs are missing" in error for error in errors)


def test_valid_parsl_bash_operator():
    spec = {
        "name": "run_analysis",
        "kind": "parsl_bash",
        "inputs": ["input_file"],
        "outputs": ["output_file"]
    }
    source = """
import parsl

@parsl.bash_app
def run_analysis(inputs=[], outputs=[]):
    return f"analysis {inputs[0]} > {outputs[0]}"
"""
    assert validate_operator(source, spec) == []
    assert validate_operator(source, spec) == []

def test_invalid_parsl_decorator():
    spec = {
        "name": "run_analysis",
        "kind": "parsl_bash",
        "inputs": ["input_file"],
        "outputs": ["output_file"]
    }
    source = """
import parsl
@parsl.python_app
def run_analysis(inputs=[], outputs=[]):
    return "some_command"
"""
    errors = validate_operator(source, spec)
    assert any("requires" in error for error in errors)

def test_duplicate_inputs():
    spec = {
        "name": "convert_trees",
        "kind": "python",
        "inputs": ["input_file", "input_file"],
        "outputs": ["output_file"]
    }
    source = """
def convert_trees(input_file, output_file):
    return output_file
"""
    errors = validate_operator(source, spec)
    assert any("duplicate" in error for error in errors)

def test_parsl_operator_does_not_use_outputs():
    spec = {
        "name": "run_analysis",
        "kind": "parsl_bash",
        "inputs": ["input_file"],
        "outputs": ["output_file"]
    }
    source = """
import parsl

@parsl.bash_app
def run_analysis(inputs=[], outputs=[]):
    return f"analysis {inputs[0]}"
"""
    errors = validate_operator(source, spec)
    assert any("does not use it" in error for error in errors)


def test_invalid_spec_with_unhashable_input():
    spec = {
        "name": "run_analysis",
        "kind": "python",
        "inputs": [{}],
        "outputs": ["output_file"]
    }

    source = """
def run_analysis(output_file):
    return output_file
"""
    errors = validate_operator(source, spec)
    assert any(
        "must contain non-empty strings" in error
        for error in errors
    )