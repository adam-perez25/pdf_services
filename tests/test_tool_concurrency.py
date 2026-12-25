"""At most a few LibreOffice, OCR and Ghostscript processes run at once,
whatever the size of the files."""
import inspect

import pytest

import app.config as config
import app.external_tools as external_tools
import app.heavy_jobs as heavy_jobs
import app.routers.health as health_router
from conftest import make_pdf

CALLS = [
    ("libreoffice", "/api/word-to-pdf", "carta.docx", b"PK\x03\x04 contenido"),
    ("ghostscript", "/api/compress", "a.pdf", make_pdf(1)),
    ("ghostscript", "/api/pdfa", "a.pdf", make_pdf(1)),
    ("ghostscript", "/api/repair", "a.pdf", make_pdf(1)),
    ("ocr", "/api/ocr", "a.pdf", make_pdf(1)),
]


@pytest.fixture
def tools(monkeypatch, tmp_path):
    """Pretend every tool is installed, and make running one a failure."""
    monkeypatch.setattr(external_tools, "find_soffice", lambda: "soffice")
    monkeypatch.setattr(external_tools, "find_ghostscript", lambda: "gs")
    monkeypatch.setattr(external_tools, "find_srgb_profile", lambda: tmp_path / "srgb.icc")
    monkeypatch.setattr(external_tools, "ocr_available", lambda: True)
    monkeypatch.setattr(external_tools, "run_tool", lambda *args, **kwargs: pytest.fail("must not run"))
    limiters = {tool: heavy_jobs.HeavyJobLimiter() for tool in heavy_jobs.TOOL_LIMITERS}
    monkeypatch.setattr(heavy_jobs, "TOOL_LIMITERS", limiters)
    return limiters


@pytest.mark.parametrize(("tool", "url", "name", "content"), CALLS)
def test_a_small_job_gets_503_while_its_tool_is_busy(client, documents_dir, monkeypatch, tools, tool, url, name, content):
    monkeypatch.setattr(config, "TOOL_CONCURRENCY", {key: 1 for key in tools})
    monkeypatch.setattr(config, "HEAVY_JOB_WAIT_SECONDS", 0)
    assert tools[tool].acquire(1, 1, 0)

    response = client.post(url, files={"file": (name, content)})

    assert response.status_code == 503
    assert response.json()["detail"] == heavy_jobs.TOOL_BUSY_MESSAGE
    assert response.headers["retry-after"] == "60"
    assert list(documents_dir.iterdir()) == []
    assert tools[tool].status() == {"running": 1, "reserved_mb": 1, "waiting": 0}


def test_the_slot_is_freed_when_the_job_fails(tools, monkeypatch):
    monkeypatch.setattr(config, "TOOL_CONCURRENCY", {key: 1 for key in tools})

    with pytest.raises(RuntimeError):
        with heavy_jobs.tool_slot("ocr"):
            assert tools["ocr"].status()["running"] == 1
            raise RuntimeError

    assert tools["ocr"].status() == {"running": 0, "reserved_mb": 0, "waiting": 0}


def test_default_slots():
    assert config.TOOL_CONCURRENCY == {"libreoffice": 2, "ocr": 1, "ghostscript": 2}


def test_health_does_not_need_a_worker_thread():
    assert inspect.iscoroutinefunction(health_router.health)
