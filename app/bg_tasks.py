import asyncio
import logging
import os
import queue
import threading
from concurrent.futures import Executor, Future

log = logging.getLogger("bg_tasks")
_TASKS: set[asyncio.Task] = set()


class _UnwaitedThreads(Executor):
    """A thread pool the interpreter does not wait for at exit.

    The threads of a ThreadPoolExecutor are joined when the interpreter exits,
    whatever its shutdown() was told, and a thread cannot be interrupted. These
    are daemon threads: what one is still doing at exit is abandoned.
    """

    def __init__(self, max_workers: int, name: str):
        self._max_workers = max_workers
        self._name = name
        self._work: queue.SimpleQueue = queue.SimpleQueue()
        self._idle = threading.Semaphore(0)
        self._lock = threading.Lock()
        self._started = 0

    def submit(self, fn, /, *args, **kwargs) -> Future:
        future: Future = Future()
        self._work.put((future, fn, args, kwargs))
        # An idle thread takes it; failing that a new one, up to the limit;
        # failing that it waits its turn.
        if not self._idle.acquire(blocking=False):
            with self._lock:
                if self._started < self._max_workers:
                    self._started += 1
                    threading.Thread(
                        target=self._run, name=f"{self._name}_{self._started}", daemon=True,
                    ).start()
        return future

    def _run(self) -> None:
        while True:
            future, fn, args, kwargs = self._work.get()
            if not future.set_running_or_notify_cancel():
                self._idle.release()
                continue
            result = error = None
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:
                error = exc
            # Idle before the caller has the outcome, so that a call made
            # right after one returns finds this thread and starts no other.
            self._idle.release()
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)
            # An idle thread must not keep the last outcome alive.
            del future, fn, args, kwargs, result, error


# As many threads as the event loop's default pool has.
_UNWAITED = _UnwaitedThreads(min(32, (os.process_cpu_count() or 1) + 4), "unwaited")


async def in_thread(func, /, *args):
    """Run *func* in a thread that a stopping server does not wait for.

    For work that only looks something up and can take as long as another
    machine likes: a yt-dlp lookup, a DNS query. In the event loop's default
    pool such a thread kept a stopped server running until the site answered
    or yt-dlp gave up, long past the time a container is given to stop.

    Not for a write that has to finish: nothing waits for it at exit.
    """
    return await asyncio.get_running_loop().run_in_executor(_UNWAITED, func, *args)


def create_task(coro, *, name: str | None = None) -> asyncio.Task:
    """create_task that keeps a strong reference and logs unexpected failures.

    A bare ``asyncio.create_task(...)`` is only weakly referenced by the event
    loop; if nothing else holds the returned Task, it can be garbage collected
    mid-flight. Keeping a module-level strong reference (removed once the task
    finishes) avoids that, and the done-callback surfaces otherwise-silent
    failures.
    """
    task = asyncio.get_running_loop().create_task(coro, name=name)
    _TASKS.add(task)

    def _done(t: asyncio.Task) -> None:
        _TASKS.discard(t)
        if not t.cancelled() and t.exception() is not None:
            log.error("Background task %s failed", t.get_name(), exc_info=t.exception())

    task.add_done_callback(_done)
    return task
