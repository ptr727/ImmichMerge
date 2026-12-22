"""Interrupt handling shared by the entry point and the scripts: one handler, one line, then death by the signal."""

import contextlib
import os
import signal
import sys
import types
from collections.abc import Callable, Sequence

DEFAULT_SIGNALS = (signal.SIGINT, signal.SIGTERM)

received: list[int] = []


def inside_handler(frame: types.FrameType | None, *handlers: types.CodeType) -> bool:
    """Whether the frame a signal interrupted runs one of the handlers or this function, so it came with theirs."""
    return frame is not None and (frame.f_code is inside_handler.__code__ or frame.f_code in handlers)


def on_signal(signum: int, frame: types.FrameType | None) -> None:
    """Take SIGINT and SIGTERM on one path: record the first, raise KeyboardInterrupt, and ignore any later one.

    A later signal would cut the cleanup short. Python can run it at the first instruction of this handler, before
    the first is recorded, hence the frame test.
    """
    if received or inside_handler(frame, on_signal.__code__):
        return
    received.append(signum)
    raise KeyboardInterrupt


def install_signal_handlers(signals: Sequence[signal.Signals] = DEFAULT_SIGNALS) -> None:
    """Install on_signal, leaving any signal that was inherited as ignored ignored."""
    for sig in signals:
        current = signal.getsignal(sig)
        if current is signal.SIG_IGN or (sig == signal.SIGINT and current is not signal.default_int_handler):
            continue
        signal.signal(sig, on_signal)


def reraise_signal(name: str) -> int:
    """Print one line naming the signal, then end the process by it; return the status where it cannot.

    The status is 130 on Windows. Where the signal does not end the process, such as PID 1, it is 128 plus the number.
    """
    signum = received[0] if received else int(signal.SIGINT)
    with contextlib.suppress(OSError):
        print(f"{name}: interrupted by {signal.Signals(signum).name}", file=sys.stderr)
        sys.stdout.flush()
        sys.stderr.flush()
    if sys.platform == "win32":
        return 130
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)
    return 128 + signum


def run_interruptible(entry: Callable[[], int], name: str, signals: Sequence[signal.Signals] = DEFAULT_SIGNALS) -> int:
    """Run entry with the handlers installed; an interrupt unwinds it, then ends the process by the signal.

    The record decides after entry returns. uvicorn's capture_signals re-raises a captured signal after it restores
    on_signal, which returns quietly because RecordingServer already recorded the first signal. Nothing then raises.
    """
    install_signal_handlers(signals)
    try:
        status = entry()
    except KeyboardInterrupt:
        return reraise_signal(name)
    return reraise_signal(name) if received else status
