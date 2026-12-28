"""`epoch-gate demo`, from the command to the database it starts and deletes."""

import os
import sys
import tempfile
from pathlib import Path

import pytest

from epoch_gate.__main__ import main

AS_ROOT = sys.platform != "win32" and os.geteuid() == 0


def leftovers():
    return set(Path(tempfile.gettempdir()).glob("epoch-demo-*"))


@pytest.mark.skipif(AS_ROOT, reason="PostgreSQL does not run as root")
def test_a_refused_refund_comes_back_and_is_paid(monkeypatch, capsys):
    monkeypatch.delenv("EPOCH_DSN", raising=False)
    monkeypatch.setenv("LC_ALL", "xx_XX.UTF-8")  # a language that this computer does not have
    before = leftovers()
    assert main(["demo"]) == 0
    shown = capsys.readouterr().out
    story = [
        '-> {"allowed": false, "failing": ["HOLD"]}',
        "refund_reserve: 1 reopened, 0 deleted",
        '-> {"found": true, "key": "ord-7", "args": {"amount_minor": 7000}}',
        '-> {"status": "COMMITTED"}',
        "Refunds: $70. Left on the order: $30.",
    ]
    places = [shown.find(line) for line in story]
    assert -1 not in places and places == sorted(places), shown
    assert leftovers() == before


def test_without_its_database_the_demo_says_how_to_get_it(monkeypatch, capsys):
    missing = "pixeltable_pgserver.postgres_server"
    monkeypatch.setitem(sys.modules, missing, None)  # importing it fails now
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    assert main(["demo"]) == 1
    assert 'uvx "epoch-gate[demo]" demo' in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no root")
def test_the_demo_refuses_root(monkeypatch, capsys):
    # The package would add a system user and open up folders to make it work.
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    before = leftovers()
    assert main(["demo"]) == 1
    assert "root" in capsys.readouterr().err and leftovers() == before
