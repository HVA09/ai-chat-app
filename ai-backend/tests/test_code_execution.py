"""اختبارات المفسّر الآمن."""
from app.services.tools.code_execution import (
    CodeExecutionError,
    execute_python_code,
    extract_code_request,
)


def test_extract_code_command():
    assert extract_code_request("/python print(2 + 3)") == "print(2 + 3)"
    assert extract_code_request("/py print(7 * 6)") == "print(7 * 6)"
    assert extract_code_request("print(2 + 3)") is None


def test_safe_python_execution():
    result = execute_python_code(
        "values = [1, 2, 3, 4]\nprint(sum(values))\nprint(mean(values))"
    )
    assert "10" in result
    assert "2.5" in result


def test_safe_python_rejects_imports():
    try:
        execute_python_code("import os\nos.system('echo hacked')")
    except CodeExecutionError:
        pass
    else:
        raise AssertionError("unsafe import was accepted")


def test_safe_python_rejects_attribute_access():
    try:
        execute_python_code("().__class__.__mro__")
    except CodeExecutionError:
        pass
    else:
        raise AssertionError("unsafe attribute access was accepted")


def test_safe_python_rejects_blocked_builtins():
    try:
        execute_python_code("print(open('/etc/passwd').read())")
    except CodeExecutionError:
        pass
    else:
        raise AssertionError("blocked builtin was accepted")


def test_safe_python_timeout():
    try:
        execute_python_code("while True: pass")
    except CodeExecutionError as exc:
        assert "المهلة" in str(exc)
    else:
        raise AssertionError("infinite loop was accepted")


def test_safe_python_rejects_dunder_import_and_dynamic_evaluation():
    for code in (
        "__import__('os')",
        "eval('2 + 2')",
        "getattr(str, '__class__')",
        "print(__builtins__)",
    ):
        try:
            execute_python_code(code)
        except CodeExecutionError:
            pass
        else:
            raise AssertionError(f"unsafe dynamic access was accepted: {code}")


def test_safe_python_rejects_comprehensions_and_callable_attributes():
    for code in (
        "print([x for x in range(3)])",
        "print(str.upper('hello'))",
        "print((1).__class__)",
    ):
        try:
            execute_python_code(code)
        except CodeExecutionError:
            pass
        else:
            raise AssertionError(f"unsafe syntax was accepted: {code}")


def test_safe_python_limits_output_size():
    result = execute_python_code("print('x' * 20000)")
    assert len(result) <= 12000


def test_safe_python_rejects_ast_with_too_many_nodes():
    code = "values = [" + ",".join(["1"] * 2200) + "]"
    try:
        execute_python_code(code)
    except CodeExecutionError as exc:
        assert "تعقيد البنية" in str(exc)
    else:
        raise AssertionError("oversized AST was accepted")


def test_safe_python_rejects_excessive_ast_depth():
    code = "value = " + "not " * 80 + "True"
    try:
        execute_python_code(code)
    except CodeExecutionError as exc:
        assert "تداخل البنية" in str(exc)
    else:
        raise AssertionError("deep AST was accepted")


def test_safe_python_applies_resource_limits_in_child_process(monkeypatch):
    from app.services.tools import code_execution

    captured = {}

    class FakeProcess:
        returncode = 0

        def communicate(self, timeout=None):
            captured["timeout"] = timeout
            return b"ok", None

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return FakeProcess()

    monkeypatch.setattr(code_execution.subprocess, "Popen", fake_popen)

    assert code_execution.execute_python_code("print('ok')") == "ok"
    assert "preexec_fn" not in captured["kwargs"]
    assert "resource.setrlimit" in captured["command"][-1]
    assert captured["timeout"] == code_execution.MAX_EXECUTION_SECONDS
