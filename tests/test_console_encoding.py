"""Output a Windows console cannot encode is replaced, not a crash.

On a strict cp1252 stream a character the console cannot encode raises. The
reconfigure in main() sets "replace" so tool output never crashes the run.
"""

import io
import sys

import pytest

from mutator.cli import main


def _strict_cp1252():
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")


def test_help_output_is_replaced_not_raised_on_cp1252(monkeypatch):
    out, err = _strict_cp1252(), _strict_cp1252()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    with pytest.raises(SystemExit) as done:
        main(["--help"])
    assert done.value.code == 0
    out.flush()
    raw = out.buffer.getvalue()
    assert b"Usage:" in raw
    # mutator's help is pure ASCII, so this stream alone proves no crash. The
    # replace policy is asserted directly; the replaced-character behavior is
    # covered by crapper's test, whose help contains U+2212.
    assert out.errors == "replace"
