"""The stored organizer and signature uploads cannot fill the disk."""
import pytest

import app.config as config


def upload(client, content: bytes):
    return client.post("/api/documents", files={"file": ("a.pdf", content)})


def test_uploads_stop_at_the_total_size_of_the_documents_folder(client, documents_dir, sample_pdf, monkeypatch):
    monkeypatch.setattr(config, "DOCUMENTS_MAX_MB", 1)
    stored = documents_dir / f"{'0' * 32}.pdf"
    stored.write_bytes(b"x" * (1024 * 1024 - len(sample_pdf) + 1))

    response = upload(client, sample_pdf)

    assert response.status_code == 507
    assert "espacio" in response.json()["detail"]
    assert list(documents_dir.iterdir()) == [stored]


def test_an_upload_that_fits_exactly_is_accepted(client, documents_dir, sample_pdf, monkeypatch):
    monkeypatch.setattr(config, "DOCUMENTS_MAX_MB", 1)
    (documents_dir / f"{'0' * 32}.pdf").write_bytes(b"x" * (1024 * 1024 - len(sample_pdf)))

    assert upload(client, sample_pdf).status_code == 200


def test_uploads_keep_some_disk_free(client, documents_dir, sample_pdf, monkeypatch):
    monkeypatch.setattr(config, "DOCUMENTS_MIN_FREE_MB", 10**12)

    response = upload(client, sample_pdf)

    assert response.status_code == 507
    assert list(documents_dir.iterdir()) == []


def test_job_files_do_not_count_towards_the_quota(client, documents_dir, sample_pdf, monkeypatch):
    monkeypatch.setattr(config, "DOCUMENTS_MAX_MB", 1)
    job = "1" * 32
    for name in (f"{job}.zip", f"{job}.in.pdf", f"{job}.out.pdf", f"{job}.txt", "notes.pdf"):
        (documents_dir / name).write_bytes(b"x" * (1024 * 1024))

    assert upload(client, sample_pdf).status_code == 200
