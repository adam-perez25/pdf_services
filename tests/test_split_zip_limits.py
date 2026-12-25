"""split-zip stops before it fills the temporary disk, and can be cancelled."""
import errno

import pytest

import app.cancellation as cancellation
import app.config as config
import app.routers.split as split_router


def split(client, content: bytes):
    return client.post("/api/split-zip", files={"file": ("informe.pdf", content)}, data={"mode": "pages"})


def test_the_total_size_of_the_parts_is_capped(client, documents_dir, sample_pdf, monkeypatch):
    monkeypatch.setattr(config, "SPLIT_ZIP_MAX_MB", 0)

    response = split(client, sample_pdf)

    assert response.status_code == 400
    assert "máximo" in response.json()["detail"]
    assert list(documents_dir.iterdir()) == []


def test_free_space_is_kept_while_writing_parts(client, documents_dir, sample_pdf, monkeypatch):
    monkeypatch.setattr(config, "SPLIT_ZIP_MIN_FREE_MB", 10**12)

    response = split(client, sample_pdf)

    assert response.status_code == 507
    assert "espacio" in response.json()["detail"]
    assert list(documents_dir.iterdir()) == []


def test_a_disk_that_fills_is_reported_as_such(client, documents_dir, sample_pdf, monkeypatch):
    def full(writer):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(split_router, "write_pdf_to_file", full)

    response = split(client, sample_pdf)

    assert response.status_code == 507
    assert list(documents_dir.iterdir()) == []


def test_a_client_that_left_cancels_the_split(client, documents_dir, sample_pdf, monkeypatch):
    monkeypatch.setattr(cancellation, "_client_left", lambda request: True)

    response = split(client, sample_pdf)

    assert response.status_code == cancellation.CANCELLED_STATUS
    assert list(documents_dir.iterdir()) == []
