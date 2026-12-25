"""Split and the page organizer keep the form fields of the pages they keep."""
from io import BytesIO
import json
import zipfile

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)


def form_pdf() -> bytes:
    """Three pages. "nombre" has one widget on page 1; "comun" has one on pages
    1 and 2 under a parent field; "secreto" lives only on page 3, and "firma"
    is a signed signature field on page 1."""
    writer = PdfWriter()
    pages = [writer.add_blank_page(200, 200) for _ in range(3)]
    for number, page in enumerate(pages, start=1):
        stream = DecodedStreamObject()
        stream.set_data(f"% CONTENT-OF-PAGE-{number}".encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
        page[NameObject("/Annots")] = ArrayObject()

    def widget(page, **entries):
        dictionary = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Widget"),
            NameObject("/Rect"): ArrayObject(NumberObject(value) for value in (10, 10, 100, 30)),
            NameObject("/P"): page.indirect_reference,
            **{NameObject(f"/{key}"): value for key, value in entries.items()},
        })
        reference = writer._add_object(dictionary)
        page["/Annots"].append(reference)
        return reference

    def text_field(name, value):
        return {"FT": NameObject("/Tx"), "T": TextStringObject(name), "V": TextStringObject(value)}

    single = widget(pages[0], **text_field("nombre", "Ana"))
    shared = DictionaryObject({NameObject(f"/{key}"): value for key, value in text_field("comun", "Girona").items()})
    shared_reference = writer._add_object(shared)
    shared[NameObject("/Kids")] = ArrayObject(widget(page, Parent=shared_reference) for page in pages[:2])
    secret = widget(pages[2], **text_field("secreto", "CONTENT-OF-SECRET"))
    signature = widget(pages[0], FT=NameObject("/Sig"), T=TextStringObject("firma"),
                       V=DictionaryObject({NameObject("/Type"): NameObject("/Sig")}))
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject({
        NameObject("/Fields"): ArrayObject([single, shared_reference, secret, signature]),
        NameObject("/DA"): TextStringObject("/Helv 0 Tf 0 g"),
    })
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def plain_bytes(content: bytes) -> bytes:
    """Every object of the PDF, uncompressed, to look for leaked data."""
    reader = PdfReader(BytesIO(content))
    found = []
    for number in range(1, reader.trailer["/Size"]):
        item = reader.get_object(number)
        found.append(item.get_data() if hasattr(item, "get_data") else repr(item).encode())
    return b"\n".join(found)


def values(content: bytes) -> dict:
    fields = PdfReader(BytesIO(content)).get_fields() or {}
    return {name: field.get("/V") for name, field in fields.items()}


def split(client, start: int, end: int):
    return client.post(
        "/api/split", files={"file": ("ficha.pdf", form_pdf())}, data={"start_page": start, "end_page": end}
    )


def test_split_keeps_the_fields_of_the_kept_pages_only(client):
    response = split(client, 1, 1)

    assert response.status_code == 200
    assert values(response.content) == {"nombre": "Ana", "comun": "Girona", "firma": None}
    assert PdfReader(BytesIO(response.content)).trailer["/Root"]["/AcroForm"]["/DA"] == "/Helv 0 Tf 0 g"
    data = plain_bytes(response.content)
    assert b"CONTENT-OF-PAGE-1" in data
    assert not any(leak in data for leak in (b"CONTENT-OF-PAGE-2", b"CONTENT-OF-PAGE-3", b"CONTENT-OF-SECRET"))


def test_split_zip_keeps_fields_in_every_part(client):
    response = client.post("/api/split-zip", files={"file": ("ficha.pdf", form_pdf())}, data={"mode": "pages"})

    with zipfile.ZipFile(BytesIO(response.content)) as archive:
        parts = [archive.read(name) for name in archive.namelist()]
    assert [sorted(values(part)) for part in parts] == [["comun", "firma", "nombre"], ["comun"], ["secreto"]]


def test_a_duplicated_page_gets_its_own_widgets_of_the_same_fields(client):
    response = client.post(
        "/api/edit-pages",
        files={"file": ("ficha.pdf", form_pdf())},
        data={"pages": json.dumps([{"page": 1}, {"page": 1}])},
    )

    assert response.status_code == 200
    reader = PdfReader(BytesIO(response.content))
    fields = reader.trailer["/Root"]["/AcroForm"]["/Fields"]
    assert sorted(field.get_object()["/T"] for field in fields) == ["comun", "firma", "nombre"]
    widgets = [[annot.idnum for annot in page["/Annots"]] for page in reader.pages]
    assert not set(widgets[0]) & set(widgets[1])
    for field in fields:
        kids = field.get_object()["/Kids"]
        assert sorted(kid.idnum for kid in kids) == sorted(
            annot.idnum for page in reader.pages for annot in page["/Annots"]
            if annot.get_object()["/Parent"].indirect_reference.idnum == field.idnum
        )
        assert len(kids) == 2
    for page in reader.pages:
        assert all(annot.get_object()["/P"].indirect_reference == page.indirect_reference for annot in page["/Annots"])
    assert values(response.content)["nombre"] == "Ana"


def test_a_pdf_without_a_form_gets_none(client, sample_pdf):
    response = client.post("/api/split", files={"file": ("a.pdf", sample_pdf)})

    assert "/AcroForm" not in PdfReader(BytesIO(response.content)).trailer["/Root"]


def test_a_broken_form_does_not_stop_the_split(client):
    writer = PdfWriter(clone_from=BytesIO(form_pdf()))
    writer.root_object[NameObject("/AcroForm")] = NumberObject(7)
    output = BytesIO()
    writer.write(output)

    response = client.post("/api/split", files={"file": ("rota.pdf", output.getvalue())})

    assert response.status_code == 200
    assert len(PdfReader(BytesIO(response.content)).pages) == 3
