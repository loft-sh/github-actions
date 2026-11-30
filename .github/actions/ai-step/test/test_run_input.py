"""read_input(): inline input plus input-file, and the fail-soft path when
the file cannot be read. input-file is how callers pass data past the
128 KiB per-variable env limit, so the file path must never end the step
with a non-zero exit."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "run.py"


@pytest.fixture
def run(monkeypatch, tmp_path):
    out = tmp_path / "github_output"
    out.write_text("")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.delenv("INPUT_INPUT", raising=False)
    monkeypatch.delenv("INPUT_INPUT_FILE", raising=False)
    spec = importlib.util.spec_from_file_location("ai_step_run_input", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.github_output = out
    return mod


def test_inline_input_only(run, monkeypatch):
    monkeypatch.setenv("INPUT_INPUT", "inline")
    assert run.read_input() == "inline"


def test_empty_when_nothing_set(run):
    assert run.read_input() == ""


def test_file_only(run, monkeypatch, tmp_path):
    f = tmp_path / "in.json"
    f.write_text('{"prs": []}')
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    assert run.read_input() == '{"prs": []}'


def test_inline_then_file(run, monkeypatch, tmp_path):
    f = tmp_path / "in.txt"
    f.write_text("from file")
    monkeypatch.setenv("INPUT_INPUT", "inline")
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    assert run.read_input() == "inline\n\nfrom file"


def test_file_larger_than_env_limit(run, monkeypatch, tmp_path):
    big = "a" * (200 * 1024)
    f = tmp_path / "big.txt"
    f.write_text(big)
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    assert run.read_input() == big


def test_missing_file_fails_soft(run, monkeypatch, tmp_path):
    monkeypatch.setenv("INPUT_INPUT_FILE", str(tmp_path / "absent.json"))
    with pytest.raises(SystemExit) as exc:
        run.read_input()
    assert exc.value.code == 0
    out = run.github_output.read_text()
    assert "conclusion=failed" in out
    assert "result<<AISTEP_EOF\n\nAISTEP_EOF" in out
    # the reason output carries the cause so a caller need not read the log
    assert "reason=input-file could not be read" in out


def test_invalid_utf8_file_is_read_with_replacement(run, monkeypatch, tmp_path):
    # a stray non-UTF-8 byte must not end the step with a traceback and
    # exit 1: the bytes decode to U+FFFD and the model reads the rest
    f = tmp_path / "latin1.txt"
    f.write_bytes(b"caf\xe9 and \xff\xfe tail")
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    assert run.read_input() == "caf\ufffd and \ufffd\ufffd tail"
    assert "conclusion=failed" not in run.github_output.read_text()


def test_invalid_utf8_file_keeps_inline_input(run, monkeypatch, tmp_path):
    f = tmp_path / "bad.bin"
    f.write_bytes(b"\x80\x81")
    monkeypatch.setenv("INPUT_INPUT", "inline")
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    assert run.read_input() == "inline\n\n\ufffd\ufffd"


# --- input-file-mode mount: the file as bytes to upload ------------------------


@pytest.fixture
def mount_env(monkeypatch):
    monkeypatch.delenv("INPUT_INPUT_FILE_MODE", raising=False)


def test_include_file_false_leaves_the_file_out(run, monkeypatch, tmp_path):
    f = tmp_path / "in.json"
    f.write_text("from file")
    monkeypatch.setenv("INPUT_INPUT", "inline")
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    assert run.read_input(include_file=False) == "inline"


def test_read_mount_none_without_input_file(run, mount_env):
    assert run.read_mount() is None


def test_read_mount_keeps_bytes_exactly(run, monkeypatch, tmp_path):
    # the mounted copy is byte for byte what the caller wrote, invalid
    # UTF-8 included; only the inline path decodes with replacement
    raw = b'{"log": "caf\xe9"}\n'
    f = tmp_path / "agent-input.json"
    f.write_bytes(raw)
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    m = run.read_mount()
    assert m.data == raw
    assert m.name == "agent-input.json"
    assert m.media_type == "application/json"
    assert m.path == "/mnt/session/uploads/agent-input.json"


@pytest.mark.parametrize("name,media", [
    ("notes.md", "text/markdown"), ("rows.CSV", "text/csv"),
    ("cfg.yml", "application/yaml"), ("run.log", "text/plain"),
    ("noext", "text/plain"),
])
def test_read_mount_media_type_follows_the_suffix(run, monkeypatch, tmp_path, name, media):
    f = tmp_path / name
    f.write_text("x")
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    assert run.read_mount().media_type == media


@pytest.mark.parametrize("path,want", [
    ("/tmp/w/agent-input.json", "agent-input.json"),
    ("C:\\runner\\temp\\in put.json", "in_put.json"),
    ("/tmp/.hidden.json", "hidden.json"),
    ("/tmp/--flag.json", "flag.json"),
    ("/tmp/a'b;$(rm).json", "a_b_rm_.json"),
    ("/tmp/...", "input"),
])
def test_mount_name_is_a_safe_suffix(run, path, want):
    assert run.mount_name(path) == want


def test_mount_name_is_capped(run):
    assert len(run.mount_name("/x/" + "a" * 300 + ".json")) == 96


def test_read_mount_missing_file_fails_soft(run, monkeypatch, tmp_path):
    monkeypatch.setenv("INPUT_INPUT_FILE", str(tmp_path / "absent.json"))
    with pytest.raises(SystemExit) as exc:
        run.read_mount()
    assert exc.value.code == 0
    assert "reason=input-file could not be read" in run.github_output.read_text()


def test_read_mount_empty_file_fails_soft(run, monkeypatch, tmp_path):
    f = tmp_path / "empty.json"
    f.write_bytes(b"")
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    with pytest.raises(SystemExit):
        run.read_mount()
    assert "reason=input-file is empty" in run.github_output.read_text()


def test_read_mount_over_cap_fails_soft(run, monkeypatch, tmp_path):
    monkeypatch.setattr(run, "MOUNT_MAX_BYTES", 8)
    f = tmp_path / "big.json"
    f.write_bytes(b"x" * 9)
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    with pytest.raises(SystemExit):
        run.read_mount()
    out = run.github_output.read_text()
    assert "conclusion=failed" in out
    assert "8-byte mount cap" in out


def test_read_mount_at_cap_is_accepted(run, monkeypatch, tmp_path):
    monkeypatch.setattr(run, "MOUNT_MAX_BYTES", 8)
    f = tmp_path / "edge.json"
    f.write_bytes(b"x" * 8)
    monkeypatch.setenv("INPUT_INPUT_FILE", str(f))
    assert run.read_mount().data == b"x" * 8


@pytest.mark.parametrize("value,want", [("", "inline"), ("  ", "inline"),
                                        ("inline", "inline"), ("mount", "mount"),
                                        ("both", "both")])
def test_input_file_mode_values(run, monkeypatch, value, want):
    monkeypatch.setenv("INPUT_INPUT_FILE_MODE", value)
    assert run.input_file_mode() == want


def test_input_file_mode_unknown_fails_soft(run, monkeypatch):
    monkeypatch.setenv("INPUT_INPUT_FILE_MODE", "Mount")
    with pytest.raises(SystemExit):
        run.input_file_mode()
    assert "reason=invalid input-file-mode 'Mount'" in run.github_output.read_text()


@pytest.mark.parametrize("timeout,want", [(1, 3601), (2700, 6300),
                                          (10 ** 9, 7776000)])
def test_mount_expiry_is_the_timeout_plus_an_hour_within_bounds(run, timeout, want):
    assert run.mount_expiry(timeout) == want
