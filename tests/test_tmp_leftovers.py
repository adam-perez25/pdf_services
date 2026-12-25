"""Scratch folders left by a crash are removed at startup, and nothing else is."""
from pathlib import Path
import subprocess
import tempfile

import pytest

import app.config as config
import app.documents as documents
import app.external_tools as external_tools

LEFTOVERS = ["pdf-toolkit-ocr-ab12_cd3", "pdf-toolkit-gs-00000000", "pdf-toolkit-office-zzzzzzzz"]
UNRELATED = [
    "pdf-toolkit-documents",
    "pdf-toolkit-gs-notes",
    "pdf-toolkit-gs-backup-2024",
    "pdf-toolkit-other-abcdefgh",
    "my-pdf-toolkit-ocr-abcdefgh",
    "tmpabcdefgh",
]


@pytest.fixture
def temp_dir(tmp_path, monkeypatch):
    path = tmp_path / "temp"
    path.mkdir()
    monkeypatch.setattr(config, "TEMP_DIR", path)
    return path


def test_startup_removes_only_this_apps_scratch_folders(temp_dir, documents_dir, monkeypatch):
    for name in LEFTOVERS + UNRELATED:
        (temp_dir / name).mkdir()
        (temp_dir / name / "page.png").write_bytes(b"x")
    stray_file = temp_dir / "pdf-toolkit-gs-11111111"
    stray_file.write_bytes(b"x")
    monkeypatch.setattr(documents.threading, "Thread", lambda **kwargs: type("T", (), {"start": lambda self: None})())

    documents.start_document_sweeper()

    assert sorted(path.name for path in temp_dir.iterdir()) == sorted(UNRELATED + [stray_file.name])


def test_office_conversions_use_a_folder_the_sweep_knows(client, monkeypatch):
    seen = []

    def run_tool(command, timeout, env=None):
        seen.append(Path(command[-1]).parent.name)
        return subprocess.CompletedProcess(command, 1, "", "fallo")

    monkeypatch.setattr(external_tools, "find_soffice", lambda: "soffice")
    monkeypatch.setattr(external_tools, "run_tool", run_tool)

    client.post("/api/word-to-pdf", files={"file": ("carta.docx", b"PK\x03\x04 contenido")})

    assert documents.SCRATCH_FOLDER_NAME.fullmatch(seen[0])
