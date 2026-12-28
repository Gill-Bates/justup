#!/usr/bin/env python3
#
# tests/test_main_entrypoint.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""app.__main__.main(): a SIGINT re-raised by uvicorn after shutdown must end quietly."""

from __future__ import annotations

import signal
import sys
import types

import pytest

from app import __main__ as entry


def test_main_swallows_keyboard_interrupt_from_server_run(monkeypatch):
    class _Server:
        def __init__(self, config):
            self.config = config

        def run(self):
            raise KeyboardInterrupt

    fake_uvicorn = types.SimpleNamespace(Config=lambda *a, **kw: types.SimpleNamespace(args=a, kwargs=kw))
    cfg = types.SimpleNamespace(host="127.0.0.1", port=0, log_level="INFO")
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setitem(sys.modules, "app.main", types.SimpleNamespace(create_app=object))
    monkeypatch.setattr("app.utils.config.load_config", lambda: cfg)
    monkeypatch.setattr(entry, "make_server_class", lambda: _Server)

    assert entry.main() is None


def test_main_exits_with_a_clear_message_for_an_out_of_range_port(monkeypatch, tmp_path, capsys):
    import pytest

    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "app.main", types.SimpleNamespace(create_app=object))
    monkeypatch.setenv("JUSTUP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("JUSTUP_PORT", "70000")
    with pytest.raises(SystemExit) as raised:
        entry.main()
    assert raised.value.code == 1
    assert "JUSTUP_PORT must be between 1 and 65535" in capsys.readouterr().err


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("broken_bus", [False, True])
def test_signal_chain_closes_streams_and_preserves_uvicorn_exit(monkeypatch, caplog, signum, broken_bus):
    import uvicorn

    closed = []

    def close():
        if broken_bus:
            raise RuntimeError("stream close failed")
        closed.append(True)

    app = types.SimpleNamespace(state=types.SimpleNamespace(event_bus=types.SimpleNamespace(close_threadsafe=close)))
    server = entry.make_server_class()(uvicorn.Config(app))
    originals = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    replayed = []
    monkeypatch.setattr(signal, "raise_signal", replayed.append)
    with server.capture_signals():
        handler = signal.getsignal(signum)
        assert callable(handler)
        handler(signum, None)
        assert server.should_exit
        if signum == signal.SIGINT:
            handler(signum, None)
            assert server.force_exit
    assert {sig: signal.getsignal(sig) for sig in originals} == originals
    assert replayed == ([signum, signum] if signum == signal.SIGINT else [signum])
    if broken_bus:
        assert "callback failed" in caplog.text
    else:
        assert closed == [True]
