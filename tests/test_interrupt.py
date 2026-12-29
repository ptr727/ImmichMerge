import os
import signal
import sys
import types
from typing import Any

import pytest
from support import answering

from immich_merge import interrupt


@pytest.fixture
def received(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    record: list[int] = []
    monkeypatch.setattr(interrupt, "received", record)
    return record


def test_handler_records_the_first_signal_and_ignores_later_ones(received: list[int]) -> None:
    with pytest.raises(KeyboardInterrupt):
        interrupt.on_signal(signal.SIGTERM, None)
    interrupt.on_signal(signal.SIGINT, None)
    assert received == [signal.SIGTERM]


@pytest.mark.parametrize("handler", [interrupt.on_signal, interrupt.inside_handler])
def test_handler_ignores_a_signal_that_interrupts_itself(handler: types.FunctionType, received: list[int]) -> None:
    fired: list[bool] = []

    def profile(frame: types.FrameType, event: str, _arg: object) -> None:
        if event == "call" and frame.f_code is handler.__code__ and not fired:
            fired.append(True)
            interrupt.on_signal(signal.SIGINT, frame)

    sys.setprofile(profile)
    try:
        with pytest.raises(KeyboardInterrupt):
            interrupt.on_signal(signal.SIGTERM, None)
    finally:
        sys.setprofile(None)
    assert received == [signal.SIGTERM]


def test_every_ignored_signal_stays_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    installed: dict[int, Any] = {}
    ignored = {signal.SIGINT, signal.SIGHUP}

    def current(sig: int) -> object:
        return signal.SIG_IGN if sig in ignored else signal.default_int_handler

    def install(sig: int, handler: object) -> object:
        return installed.setdefault(sig, handler)

    monkeypatch.setattr(signal, "getsignal", current)
    monkeypatch.setattr(signal, "signal", install)
    interrupt.install_signal_handlers((signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
    assert installed == {signal.SIGTERM: interrupt.on_signal}


def test_an_interrupt_ends_the_run_through_reraise(monkeypatch: pytest.MonkeyPatch, received: list[int]) -> None:
    def entry() -> int:
        received.append(signal.SIGTERM)
        raise KeyboardInterrupt

    monkeypatch.setattr(interrupt, "install_signal_handlers", answering(None))

    def status_of(name: str) -> int:
        return 128 + len(name)

    monkeypatch.setattr(interrupt, "reraise_signal", status_of)
    assert interrupt.run_interruptible(entry, "abc") == 131


def test_a_signal_recorded_by_a_swallowed_interrupt_still_ends_the_run(
    monkeypatch: pytest.MonkeyPatch, received: list[int]
) -> None:
    monkeypatch.setattr(interrupt, "install_signal_handlers", answering(None))
    monkeypatch.setattr(interrupt, "reraise_signal", answering(143))

    def swallowed() -> int:
        received.append(signal.SIGTERM)
        return 0

    assert interrupt.run_interruptible(swallowed, "x") == 143


def test_a_run_without_a_signal_keeps_its_status(monkeypatch: pytest.MonkeyPatch, received: list[int]) -> None:
    monkeypatch.setattr(interrupt, "install_signal_handlers", answering(None))
    assert interrupt.run_interruptible(lambda: 3, "x") == 3
    assert received == []


def test_reraise_returns_the_status_where_the_signal_cannot_end_the_process(
    monkeypatch: pytest.MonkeyPatch, received: list[int], capsys: pytest.CaptureFixture[str]
) -> None:
    received.append(signal.SIGTERM)
    monkeypatch.setattr(os, "kill", answering(None))
    monkeypatch.setattr(signal, "signal", answering(None))
    assert interrupt.reraise_signal("tool") == 128 + signal.SIGTERM
    assert "tool: interrupted by SIGTERM" in capsys.readouterr().err


def test_reraise_survives_a_closed_error_stream(monkeypatch: pytest.MonkeyPatch, received: list[int]) -> None:
    class Broken:
        def write(self, _text: str) -> int:
            raise BrokenPipeError

        def flush(self) -> None:
            raise BrokenPipeError

    sent: list[int] = []
    received.append(signal.SIGTERM)
    monkeypatch.setattr(sys, "stderr", Broken())

    def kill(_pid: int, sig: int) -> None:
        sent.append(sig)

    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(signal, "signal", answering(None))
    assert interrupt.reraise_signal("tool") == 128 + signal.SIGTERM
    assert sent == [signal.SIGTERM]
