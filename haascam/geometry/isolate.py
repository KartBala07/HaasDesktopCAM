"""Run a function in a spawned child process with a timeout and crash detection."""

from __future__ import annotations

import multiprocessing
from collections.abc import Callable

from .errors import StepError

TIMEOUT_SECONDS = 120.0


def _child(conn, func: Callable, args: tuple) -> None:
    try:
        reply = ("ok", func(*args))
    except StepError as exc:
        reply = ("step-error", str(exc))
    except BaseException as exc:  # noqa: BLE001 - everything must reach the parent
        reply = ("failed", f"{type(exc).__name__}: {exc}"[:300])
    conn.send(reply)
    conn.close()


def run_isolated(func: Callable, args: tuple, timeout: float = TIMEOUT_SECONDS):
    """Call `func(*args)` in a fresh process. `func` and `args` must be picklable.

    Raises StepError if the child reports a problem, crashes or runs longer than `timeout`.
    """
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_child, args=(sender, func, args), daemon=True)
    try:
        process.start()
        sender.close()  # so that a dead child shows up as end-of-file
        if not receiver.poll(timeout):
            raise StepError(
                f"Reading the STEP file took longer than {timeout:.0f} s and was stopped. "
                "Simplify the model or split it into smaller parts."
            )
        try:
            status, payload = receiver.recv()
        except (EOFError, OSError) as exc:
            process.join(5)
            raise StepError(
                f"The geometry engine crashed while reading this file (exit code {process.exitcode}). "
                "The file is probably damaged; export it again from your CAD program."
            ) from exc
    finally:
        receiver.close()
        if process.pid is not None:
            process.join(1)
            if process.is_alive():
                process.kill()
                process.join(5)
    if status == "ok":
        return payload
    if status == "step-error":
        raise StepError(payload)
    raise StepError(f"The geometry engine could not process this file ({payload}).")
