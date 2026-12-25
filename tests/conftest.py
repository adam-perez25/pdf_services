from io import BytesIO

from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
import pytest

import app.config as config
import app.main as main


@pytest.fixture
def documents_dir(tmp_path, monkeypatch):
    # Keep uploaded documents out of the real temporary folder.
    path = tmp_path / "documents"
    path.mkdir()
    monkeypatch.setattr(config, "DOCUMENTS_DIR", path)
    return path


@pytest.fixture
def client(documents_dir):
    return TestClient(main.app)


def make_pdf(page_count: int) -> bytes:
    # Page n is n * 100 points wide, so tests can tell pages apart by width.
    images = [Image.new("RGB", (n * 100, 300), "white") for n in range(1, page_count + 1)]
    output = BytesIO()
    images[0].save(output, format="PDF", save_all=True, append_images=images[1:], resolution=72)
    return output.getvalue()


def make_png(color: str = "teal") -> bytes:
    output = BytesIO()
    Image.new("RGB", (60, 80), color).save(output, format="PNG")
    return output.getvalue()


def page_layout(content: bytes) -> list[tuple[int, int]]:
    """Return (width in points, rotation) for each page of a PDF."""
    reader = PdfReader(BytesIO(content))
    return [(round(float(page.mediabox.width)), page.rotation) for page in reader.pages]


@pytest.fixture
def sample_pdf() -> bytes:
    return make_pdf(4)


def sideways_text_pdf() -> bytes:
    """A portrait page whose text runs from bottom to top, which makes
    Ghostscript's automatic page rotation turn the page."""
    writer = PdfWriter()
    page = writer.add_blank_page(595, 842)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    stream = DecodedStreamObject()
    lines = "".join(
        f"BT /F1 14 Tf 0 1 -1 0 {60 + 20 * n} 60 Tm (Texto escrito de lado en la pagina) Tj ET\n" for n in range(20)
    )
    stream.set_data(lines.encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()
