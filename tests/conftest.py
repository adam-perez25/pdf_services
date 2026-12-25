from io import BytesIO

from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject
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


def shared_contents_pdf(page_count: int, as_array: bool = False) -> bytes:
    """A PDF whose pages all point to the same content stream ("Base"), either
    directly or through one shared /Contents array object."""
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    resources = writer._add_object(DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    }))
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 40 400 Td (Base) Tj ET")
    reference = writer._add_object(stream)
    if as_array:
        reference = writer._add_object(ArrayObject([reference]))
    for _ in range(page_count):
        page = writer.add_blank_page(595, 842)
        page[NameObject("/Resources")] = resources
        page[NameObject("/Contents")] = reference
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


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


def filled_form_pdf() -> bytes:
    """A one-page PDF with a filled text field whose appearance is a black box."""
    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)
    appearance = DecodedStreamObject()
    appearance.set_data(b"0 g 0 0 160 100 re f")
    appearance.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Form"),
        NameObject("/BBox"): ArrayObject(NumberObject(value) for value in (0, 0, 160, 100)),
    })
    field = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/FT"): NameObject("/Tx"),
        NameObject("/T"): TextStringObject("nombre"),
        NameObject("/V"): TextStringObject("Ana"),
        NameObject("/F"): NumberObject(4),
        NameObject("/Rect"): ArrayObject(NumberObject(value) for value in (20, 50, 180, 150)),
        NameObject("/AP"): DictionaryObject({NameObject("/N"): writer._add_object(appearance)}),
    }))
    page[NameObject("/Annots")] = ArrayObject([field])
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject({NameObject("/Fields"): ArrayObject([field])})
    output = BytesIO()
    writer.write(output)
    return output.getvalue()
