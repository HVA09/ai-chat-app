"""اختبارات المفسّر الآمن."""
import pytest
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


def test_ast_node_budget_rejects_high_node_count_before_spawn():
    with pytest.raises(CodeExecutionError, match="عدد العقد"):
        execute_python_code("x=1;" * 900)


def test_ast_depth_budget_rejects_deeply_nested_code():
    code = "[" * 100 + "1" + "]" * 100
    with pytest.raises(CodeExecutionError, match="عمق العقد"):
        execute_python_code(code)


def test_parser_resource_failures_are_normalized():
    code = "[" * 2000 + "1" + "]" * 2000
    with pytest.raises(CodeExecutionError) as raised:
        execute_python_code(code)
    assert "/" not in str(raised.value)
    assert "Traceback" not in str(raised.value)


def test_async_python_does_not_block_event_loop():
    import asyncio

    from app.services.tools.code_execution import execute_python_code_async

    async def scenario():
        ticks = 0
        done = False

        async def heartbeat():
            nonlocal ticks
            while not done:
                ticks += 1
                await asyncio.sleep(0.01)

        beat = asyncio.create_task(heartbeat())
        try:
            with pytest.raises(CodeExecutionError, match="توقف التنفيذ"):
                await execute_python_code_async("while True: pass")
        finally:
            done = True
            await beat
        return ticks

    assert asyncio.run(scenario()) > 10


def test_async_python_cancellation_kills_process_group():
    import asyncio

    from app.services.tools.code_execution import execute_python_code_async

    async def scenario():
        task = asyncio.create_task(
            execute_python_code_async("while True: pass")
        )
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # A completed/cancelled child must not keep the loop alive. No extra
        # process is spawned here; the next bounded execution proves the loop
        # is still responsive.
        return await execute_python_code_async("print(7)")

    assert "7" in asyncio.run(scenario())
