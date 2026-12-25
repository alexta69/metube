"""Tests for ``bg_tasks``: tasks that are kept and logged, threads that are not waited for."""

from __future__ import annotations

import ast
import asyncio
import logging
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import bg_tasks


@pytest.mark.asyncio
async def test_create_task_removes_itself_from_registry_on_success():
    async def _ok():
        return 42

    task = bg_tasks.create_task(_ok(), name="ok_task")
    assert task in bg_tasks._TASKS
    result = await task
    assert result == 42
    assert task not in bg_tasks._TASKS


@pytest.mark.asyncio
async def test_create_task_logs_unhandled_exception(caplog):
    async def _boom():
        raise ValueError("kaboom")

    with caplog.at_level(logging.ERROR, logger="bg_tasks"):
        task = bg_tasks.create_task(_boom(), name="boom_task")
        with pytest.raises(ValueError):
            await task
        # Let the done-callback (scheduled via call_soon) run.
        await asyncio.sleep(0)

    assert task not in bg_tasks._TASKS
    assert any("boom_task" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_create_task_does_not_log_on_cancellation(caplog):
    async def _sleep_forever():
        await asyncio.sleep(10)

    with caplog.at_level(logging.ERROR, logger="bg_tasks"):
        task = bg_tasks.create_task(_sleep_forever(), name="cancel_task")
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)

    assert task not in bg_tasks._TASKS
    assert not any("cancel_task" in record.message for record in caplog.records)


async def test_in_thread_gives_the_result_from_another_thread():
    name = await bg_tasks.in_thread(lambda: threading.current_thread().name)
    assert name != threading.current_thread().name
    assert await bg_tasks.in_thread(divmod, 7, 2) == (3, 1)


async def test_in_thread_raises_what_the_call_raised():
    with pytest.raises(ZeroDivisionError):
        await bg_tasks.in_thread(divmod, 1, 0)
    # And the thread is there for the next call.
    assert await bg_tasks.in_thread(divmod, 1, 1) == (1, 0)


def _threads(pool) -> set[str]:
    return {thread.name for thread in threading.enumerate() if thread.name.startswith(pool._name + "_")}


def test_unwaited_threads_are_daemon_threads_and_are_used_again():
    pool = bg_tasks._UnwaitedThreads(4, "reuse")
    for _ in range(10):
        thread = pool.submit(threading.current_thread).result(5)
        assert thread.daemon
    assert _threads(pool) == {"reuse_1"}


def test_unwaited_threads_run_no_more_than_the_limit_at_once():
    pool = bg_tasks._UnwaitedThreads(3, "limit")
    release = threading.Event()
    running = threading.Semaphore(0)
    lock = threading.Lock()
    most = now = 0

    def work():
        nonlocal most, now
        with lock:
            now += 1
            most = max(most, now)
        running.release()
        release.wait(10)
        with lock:
            now -= 1

    futures = [pool.submit(work) for _ in range(8)]
    for _ in range(3):
        assert running.acquire(timeout=5)
    # The other five wait their turn rather than get threads of their own.
    assert not running.acquire(timeout=0.2)
    assert len(_threads(pool)) == 3
    release.set()
    for future in futures:
        future.result(5)
    assert most == 3
    assert len(_threads(pool)) == 3


def test_a_cancelled_call_is_not_run_and_does_not_cost_a_thread():
    pool = bg_tasks._UnwaitedThreads(1, "cancel")
    release = threading.Event()
    first = pool.submit(release.wait, 10)
    ran = []
    second = pool.submit(ran.append, "second")
    third = pool.submit(ran.append, "third")
    assert second.cancel()
    release.set()
    first.result(5)
    third.result(5)
    assert ran == ["third"]


def test_the_interpreter_exits_while_a_call_is_still_running():
    """The point of the pool: the event loop's own keeps the process until its threads end."""
    script = (
        "import asyncio, sys, threading\n"
        f"sys.path.insert(0, {str(Path(bg_tasks.__file__).parent)!r})\n"
        "import bg_tasks\n"
        "async def main():\n"
        "    started = threading.Event()\n"
        "    def stuck():\n"
        "        started.set()\n"
        "        threading.Event().wait(60)\n"
        "    call = asyncio.ensure_future(bg_tasks.in_thread(stuck))\n"
        "    await asyncio.to_thread(started.wait)\n"
        "    call.cancel()\n"
        "asyncio.run(main())\n"
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=20)
    assert (done.returncode, done.stderr) == (0, "")


@pytest.mark.parametrize("module", ["ytdl.py", "subscriptions.py"])
def test_no_lookup_runs_in_the_pool_that_exit_waits_for(module):
    """Everything these two hand to the event loop's default pool is a lookup
    yt-dlp or the resolver makes, and belongs in bg_tasks.in_thread."""
    source = Path(bg_tasks.__file__).with_name(module).read_text(encoding="utf-8")
    waited_for = [
        node.lineno for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and (node.func.attr == "to_thread" or (
            node.func.attr == "run_in_executor"
            and isinstance(node.args[0], ast.Constant) and node.args[0].value is None))
    ]
    assert waited_for == []
