"""Fill and flatten AcroForm fields (/api/fill-forms)."""
from contextlib import contextmanager
from io import BytesIO
import json

import pypdf.filters
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)
import pypdfium2
import pytest

from app import cancellation, form_appearance, heavy_jobs
from app.pdf_helpers import PDFIUM_LOCK
import app.routers.fill_forms as fill_router


READ_ONLY, MULTILINE, RADIO, COMB = 1, 1 << 12, 1 << 15, 1 << 24
COMBO, EDIT, MULTISELECT = 1 << 17, 1 << 18, 1 << 21


def name(value):
    return NameObject(value)


def numbers(*values):
    return ArrayObject(NumberObject(value) for value in values)


class FormBuilder:
    def __init__(self, width=300, height=400, rotate=0):
        self.writer = PdfWriter()
        self.page = self.writer.add_blank_page(width, height)
        if rotate:
            self.page.rotate(rotate)
        self.annots = ArrayObject()
        self.fields = ArrayObject()
        self.page[name("/Annots")] = self.annots
        self.form = DictionaryObject({name("/Fields"): self.fields, name("/DA"): TextStringObject("/Helv 0 Tf 0 g")})
        self.writer.root_object[name("/AcroForm")] = self.writer._add_object(self.form)

    def widget(self, rect, extra=None, parent=None):
        widget = DictionaryObject({
            name("/Type"): name("/Annot"),
            name("/Subtype"): name("/Widget"),
            name("/Rect"): numbers(*rect),
            name("/F"): NumberObject(4),
        })
        widget.update(extra or {})
        if parent is not None:
            widget[name("/Parent")] = parent
        reference = self.writer._add_object(widget)
        self.annots.append(reference)
        return reference

    def field(self, field_name, field_type, rect, flags=0, **extra):
        data = {name("/FT"): name(field_type), name("/T"): TextStringObject(field_name), name("/Ff"): NumberObject(flags)}
        data.update({name("/" + key): value for key, value in extra.items()})
        reference = self.widget(rect, data)
        self.fields.append(reference)
        return reference

    def stream(self, content=b"0 g 0 0 5 5 re f"):
        appearance = DecodedStreamObject()
        appearance.set_data(content)
        appearance.update({name("/Type"): name("/XObject"), name("/Subtype"): name("/Form"), name("/BBox"): numbers(0, 0, 20, 20)})
        return self.writer._add_object(appearance)

    def button_group(self, field_name, states, flags, y):
        parent = DictionaryObject({
            name("/FT"): name("/Btn"),
            name("/T"): TextStringObject(field_name),
            name("/Ff"): NumberObject(flags),
            name("/V"): name("/Off"),
        })
        reference = self.writer._add_object(parent)
        kids = ArrayObject()
        for index, state in enumerate(states):
            normal = DictionaryObject({name("/" + state): self.stream(), name("/Off"): self.stream(b"")})
            kids.append(self.widget((20 + 40 * index, y, 40 + 40 * index, y + 20), {
                name("/AP"): DictionaryObject({name("/N"): normal}),
                name("/AS"): name("/Off"),
            }, parent=reference))
        parent[name("/Kids")] = kids
        self.fields.append(reference)
        return reference

    def save(self) -> bytes:
        output = BytesIO()
        self.writer.write(output)
        return output.getvalue()


def sample_form() -> bytes:
    form = FormBuilder()
    form.field("nombre", "/Tx", (20, 340, 280, 360), TU=TextStringObject("Tu nombre"), MaxLen=NumberObject(40))
    form.field("notas", "/Tx", (20, 270, 280, 330), flags=MULTILINE)
    form.field("fijo", "/Tx", (20, 240, 280, 260), flags=READ_ONLY, V=TextStringObject("No tocar"))
    form.button_group("acepto", ["Yes"], 0, 200)
    form.button_group("talla", ["S", "M"], RADIO, 170)
    form.field("pais", "/Ch", (20, 140, 200, 160), flags=COMBO, Opt=ArrayObject([
        ArrayObject([TextStringObject("es"), TextStringObject("España")]),
        ArrayObject([TextStringObject("fr"), TextStringObject("Francia")]),
    ]))
    form.field("colores", "/Ch", (20, 70, 200, 130), flags=MULTISELECT, Opt=ArrayObject(
        TextStringObject(value) for value in ("Rojo", "Verde", "Azul")
    ))
    form.field("libre", "/Ch", (20, 40, 200, 60), flags=COMBO | EDIT, Opt=ArrayObject([TextStringObject("Uno")]))
    form.field("codigo", "/Tx", (20, 10, 140, 30), flags=COMB, MaxLen=NumberObject(6))
    return form.save()


def read(client, content, filename="form.pdf"):
    return client.post("/api/fill-forms/read", files={"file": (filename, content, "application/pdf")})


def fill(client, content, values, flatten=False, filename="form.pdf", headers=None):
    return client.post(
        "/api/fill-forms",
        files={"file": (filename, content, "application/pdf")},
        data={"values": json.dumps(values), "flatten": "true" if flatten else "false"},
        headers=headers or {},
    )


def reader_of(response) -> PdfReader:
    assert response.status_code == 200, response.text
    return PdfReader(BytesIO(response.content))


def widgets(reader, page=0):
    return [a.get_object() for a in reader.pages[page].get("/Annots", []) if a.get_object()["/Subtype"] == "/Widget"]


def ink_box(content: bytes, forms=True):
    """Bounding box (left, top, right, bottom) of the dark pixels of page 1 as displayed."""
    with PDFIUM_LOCK:
        document = pypdfium2.PdfDocument(content)
        try:
            if forms:
                document.init_forms()
            page = document[0]
            image = page.render(scale=1, may_draw_forms=forms, draw_annots=True).to_pil().convert("L")
        finally:
            document.close()
    return image.point(lambda value: 255 if value < 128 else 0).getbbox()


def text_of(content: bytes) -> str:
    return PdfReader(BytesIO(content)).pages[0].extract_text()


def test_read_lists_the_fields_and_their_types(client, documents_dir):
    response = read(client, sample_form())
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["pages"] == 1 and data["xfa"] is False and data["signed"] is False
    fields = {field["name"]: field for field in data["fields"]}
    assert {key: field["type"] for key, field in fields.items()} == {
        "nombre": "text", "notas": "multiline", "fijo": "text", "acepto": "checkbox", "talla": "radio",
        "pais": "choice", "colores": "choice", "libre": "choice", "codigo": "text",
    }
    assert fields["nombre"]["label"] == "Tu nombre" and fields["nombre"]["max_length"] == 40
    assert fields["fijo"]["read_only"] is True and fields["fijo"]["value"] == "No tocar"
    assert fields["acepto"]["value"] is False
    assert [o["value"] for o in fields["talla"]["options"]] == ["S", "M"]
    assert fields["pais"]["options"][0] == {"value": "es", "label": "España"}
    assert fields["colores"]["multi"] is True and fields["colores"]["value"] == []
    assert fields["libre"]["editable"] is True
    assert not list(documents_dir.iterdir())


VALUES = {
    "nombre": "Señor Núñez (€)",
    "notas": "Primera línea\nSegunda “línea” " + "larga " * 30,
    "acepto": True,
    "talla": "M",
    "pais": "fr",
    "colores": ["Rojo", "Azul"],
    "libre": "Otro",
    "codigo": "AB12",
}


def test_fill_stores_the_values_and_draws_them(client, documents_dir):
    response = fill(client, sample_form(), VALUES)
    reader = reader_of(response)
    fields = reader.get_fields()
    assert fields["nombre"]["/V"] == VALUES["nombre"]
    assert fields["notas"]["/V"].replace("\r", "\n") == VALUES["notas"]
    assert fields["acepto"]["/V"] == "/Yes" and fields["talla"]["/V"] == "/M"
    assert fields["pais"]["/V"] == "fr" and list(fields["colores"]["/V"]) == ["Rojo", "Azul"]
    assert "/NeedAppearances" not in reader.trailer["/Root"]["/AcroForm"]
    states = [w.get("/AS") for w in widgets(reader) if "/AS" in w]
    assert states == ["/Yes", "/Off", "/M"]
    drawn = widgets(reader)[0]["/AP"]["/N"].get_object().get_data()
    assert VALUES["nombre"].encode("cp1252").hex().encode() in drawn
    assert response.headers["content-disposition"] == 'attachment; filename="form-rellenado.pdf"'
    assert not list(documents_dir.iterdir())
    # Reading it again gives the same values back.
    again = {f["name"]: f["value"] for f in read(client, response.content).json()["fields"]}
    assert again["colores"] == ["Rojo", "Azul"] and again["talla"] == "M" and again["acepto"] is True


def test_flatten_puts_the_values_in_the_page_and_removes_the_form(client):
    response = fill(client, sample_form(), VALUES, flatten=True)
    reader = reader_of(response)
    assert "/AcroForm" not in reader.trailer["/Root"]
    assert widgets(reader) == []
    text = text_of(response.content)
    for piece in ("Señor Núñez (€)", "Primera línea", "Francia", "Otro", "No tocar", "Verde"):
        assert piece in text
    # Visible even to a viewer that knows nothing about forms.
    assert ink_box(response.content, forms=False) is not None


def test_flatten_keeps_other_annotations_and_skips_hidden_widgets(client):
    form = FormBuilder()
    form.field("visible", "/Tx", (20, 300, 280, 320), V=TextStringObject("Visible"))
    hidden = form.field("oculto", "/Tx", (20, 260, 280, 280), V=TextStringObject("Secreto"))
    hidden.get_object()[name("/F")] = NumberObject(2)
    link = DictionaryObject({name("/Type"): name("/Annot"), name("/Subtype"): name("/Link"), name("/Rect"): numbers(0, 0, 10, 10)})
    form.annots.append(form.writer._add_object(link))
    response = fill(client, form.save(), {}, flatten=True)
    reader = reader_of(response)
    assert [a.get_object()["/Subtype"] for a in reader.pages[0]["/Annots"]] == ["/Link"]
    assert "Visible" in text_of(response.content) and "Secreto" not in text_of(response.content)


def test_flatten_survives_unbalanced_page_content(client):
    form = FormBuilder()
    stream = DecodedStreamObject()
    stream.set_data(b"q 3 0 0 3 500 500 cm")  # leaves the state changed
    form.page[name("/Contents")] = form.writer._add_object(stream)
    form.field("a", "/Tx", (20, 300, 280, 320))
    response = fill(client, form.save(), {"a": "Hola"}, flatten=True)
    assert response.status_code == 200
    assert ink_box(response.content, forms=False) is not None


def test_need_appearances_values_are_drawn(client):
    form = FormBuilder()
    form.form[name("/NeedAppearances")] = BooleanObject(True)
    form.field("a", "/Tx", (20, 300, 280, 320), V=TextStringObject("Guardado"))
    content = form.save()
    for flatten in (False, True):
        response = fill(client, content, {}, flatten=flatten)
        assert response.status_code == 200
        assert ink_box(response.content) is not None
    assert "Guardado" in text_of(response.content)


@pytest.mark.parametrize("flatten", [False, True])
def test_non_latin_characters_are_refused_by_name(client, documents_dir, flatten):
    response = fill(client, sample_form(), {"nombre": "Ana 漢字"}, flatten=flatten)
    assert response.status_code == 400
    assert "Tu nombre" in response.json()["detail"] and "漢" in response.json()["detail"]
    assert not list(documents_dir.iterdir())


def test_an_untouched_non_latin_value_keeps_its_appearance(client):
    form = FormBuilder()
    appearance = form.stream()
    form.field("kanji", "/Tx", (20, 300, 280, 320), V=TextStringObject("漢字"),
               AP=DictionaryObject({name("/N"): appearance}))
    form.field("otro", "/Tx", (20, 260, 280, 280))
    response = fill(client, form.save(), {"otro": "x"}, flatten=True)
    assert response.status_code == 200, response.text
    assert ink_box(response.content) is not None


@pytest.mark.parametrize("values, message", [
    ({"fijo": "cambiado"}, "solo lectura"),
    ({"nada": "x"}, "no existe"),
    ({"nombre": 3}, "no es válido"),
    ({"acepto": "si"}, "no es válido"),
    ({"talla": "XXL"}, "no es válido"),
    ({"pais": "de"}, "no es válido"),
    ({"colores": "Rojo"}, "no es válido"),
    ({"colores": ["Negro"]}, "no es válido"),
    ({"nombre": "x" * 41}, "40"),
    ({"nombre": "dos\nlíneas"}, "una sola línea"),
    ({"codigo": "1234567"}, "6"),
])
def test_bad_values_are_refused(client, documents_dir, values, message):
    response = fill(client, sample_form(), values)
    assert response.status_code == 400
    assert message in response.json()["detail"]
    assert not list(documents_dir.iterdir())


def test_text_that_cannot_fit_is_refused(client):
    form = FormBuilder()
    form.field("a", "/Tx", (20, 300, 60, 320))
    response = fill(client, form.save(), {"a": "texto demasiado largo para una casilla tan pequeña"}, flatten=True)
    assert response.status_code == 400 and "no cabe" in response.json()["detail"]


@pytest.mark.parametrize("values", ["no json", "[1]", "[" * 100000])
def test_values_must_be_a_json_object(client, values):
    response = client.post(
        "/api/fill-forms",
        files={"file": ("f.pdf", sample_form(), "application/pdf")},
        data={"values": values},
    )
    assert response.status_code == 400


@pytest.mark.parametrize("flatten", [False, True])
@pytest.mark.parametrize("rotate", [90, 180, 270])
def test_text_reads_upright_on_rotated_pages(client, rotate, flatten):
    form = FormBuilder(width=300, height=400, rotate=rotate)
    rect = (100, 50, 130, 350) if rotate in (90, 270) else (20, 200, 280, 230)
    form.field("a", "/Tx", rect, MK=DictionaryObject({name("/R"): NumberObject(rotate)}))
    response = fill(client, form.save(), {"a": "LLLLLLLLLL"}, flatten=flatten)
    assert response.status_code == 200, response.text
    left, top, right, bottom = ink_box(response.content)
    assert right - left > 3 * (bottom - top)
    # An "L" has its foot at the bottom: the lower half holds more ink than the upper one.
    with PDFIUM_LOCK:
        document = pypdfium2.PdfDocument(response.content)
        document.init_forms()
        image = document[0].render(scale=4, may_draw_forms=True).to_pil().convert("L")
        document.close()
    ink = image.point(lambda value: 255 if value < 128 else 0)
    ink = ink.crop(ink.getbbox())
    half = ink.height // 2
    top_ink = sum(ink.crop((0, 0, ink.width, half)).histogram()[255:])
    bottom_ink = sum(ink.crop((0, half, ink.width, ink.height)).histogram()[255:])
    assert bottom_ink > top_ink * 1.3


def test_buttons_without_appearances_get_one(client):
    form = FormBuilder()
    form.field("casilla", "/Btn", (20, 300, 40, 320))
    response = fill(client, form.save(), {"casilla": True}, flatten=True)
    assert response.status_code == 200
    assert ink_box(response.content, forms=False) is not None


@pytest.mark.parametrize("path", ["read", "fill"])
def test_pdf_without_a_form(client, sample_pdf, documents_dir, path):
    response = read(client, sample_pdf) if path == "read" else fill(client, sample_pdf, {}, flatten=True)
    assert response.status_code == 400
    assert response.json()["detail"] == fill_router.NO_FORM_MESSAGE
    assert not list(documents_dir.iterdir())


def test_dynamic_xfa_is_refused(client):
    form = FormBuilder()
    form.form[name("/XFA")] = form.stream(b"<xfa/>")
    response = read(client, form.save())
    assert response.status_code == 400 and "XFA" in response.json()["detail"]


def test_hybrid_xfa_is_removed_from_the_result(client):
    form = FormBuilder()
    form.form[name("/XFA")] = form.stream(b"<xfa/>")
    form.field("a", "/Tx", (20, 300, 280, 320))
    content = form.save()
    assert read(client, content).json()["xfa"] is True
    reader = reader_of(fill(client, content, {"a": "x"}))
    assert "/XFA" not in reader.trailer["/Root"]["/AcroForm"]


def test_password_protected_pdfs(client):
    locked = PdfWriter(clone_from=PdfReader(BytesIO(sample_form())))
    locked.encrypt("secreta", algorithm="AES-256")
    output = BytesIO()
    locked.write(output)
    for response in (read(client, output.getvalue()), fill(client, output.getvalue(), {})):
        assert response.status_code == 400 and "contraseña" in response.json()["detail"]
    owner = PdfWriter(clone_from=PdfReader(BytesIO(sample_form())))
    owner.encrypt("", "dueño", algorithm="AES-256")
    output = BytesIO()
    owner.write(output)
    assert fill(client, output.getvalue(), {"nombre": "Ana"}).status_code == 200


def test_not_a_pdf(client):
    assert read(client, b"hola", "a.txt").status_code == 400
    assert read(client, b"hola", "a.pdf").status_code == 400


def test_parent_cycle_is_refused(client):
    form = FormBuilder()
    a = form.writer._add_object(DictionaryObject({name("/T"): TextStringObject("a"), name("/FT"): name("/Tx")}))
    b = form.writer._add_object(DictionaryObject({name("/T"): TextStringObject("b")}))
    a.get_object()[name("/Parent")] = b
    b.get_object()[name("/Parent")] = a
    form.widget((20, 300, 280, 320), parent=a)
    content = form.save()
    assert read(client, content).status_code == 400
    assert fill(client, content, {}).status_code == 400


@pytest.mark.parametrize("limit", ["MAX_WIDGETS", "MAX_ANNOTATIONS", "MAX_OPTIONS", "MAX_TOTAL_OPTIONS"])
def test_hostile_counts_are_refused(client, monkeypatch, limit):
    monkeypatch.setattr(fill_router, limit, 2)
    response = read(client, sample_form())
    assert response.status_code == 400 and "demasiado" in response.json()["detail"]


def test_drawing_budget(client, monkeypatch):
    monkeypatch.setattr(fill_router, "MAX_DRAWN_CHARACTERS", 5)
    response = fill(client, sample_form(), {"nombre": "demasiado"})
    assert response.status_code == 400 and "demasiado" in response.json()["detail"]


def test_cancelled_job_leaves_nothing(client, documents_dir, monkeypatch):
    draw_text = fill_router.draw_text

    def cancel_while_drawing(*args):
        cancellation.cancel_job("a" * 32)
        return draw_text(*args)

    monkeypatch.setattr(fill_router, "draw_text", cancel_while_drawing)
    response = fill(client, sample_form(), {"nombre": "Ana"}, headers={"X-Job-Id": "a" * 32})
    assert response.status_code == 499
    assert not list(documents_dir.iterdir())


def test_page(client):
    html = client.get("/fill-forms").text
    assert "/static/fill-forms.js" in html and 'id="fill-fields"' in html
    script = client.get("/static/fill-forms.js").text
    assert "innerHTML" not in script


# Hostile files: memory, CPU time and the job limiter.

MB = 1024 * 1024


def compressed(form, content: bytes):
    stream = DecodedStreamObject()
    stream.set_data(content)
    return form.writer._add_object(stream.flate_encode())


@pytest.mark.parametrize("key", ["V", "TU", "Opt"])
def test_compressed_stream_values_have_a_total_budget(client, key):
    form = FormBuilder()
    for index in range(5):
        value = compressed(form, b"x" * (3 * MB) + str(index).encode())
        if key == "Opt":
            form.field(f"c{index}", "/Ch", (20, 20 + 30 * index, 200, 40 + 30 * index), flags=COMBO,
                       Opt=ArrayObject([value]))
        else:
            form.field(f"a{index}", "/Tx", (20, 20 + 30 * index, 200, 40 + 30 * index), **{key: value})
    content = form.save()
    for response in (read(client, content), fill(client, content, {})):
        assert response.status_code == 400 and response.json()["detail"] == fill_router.TOO_COMPLEX_MESSAGE


def test_default_appearance_streams_count_towards_the_budget(client):
    form = FormBuilder()
    values = {}
    for index in range(5):
        form.field(f"a{index}", "/Tx", (20, 20 + 30 * index, 200, 40 + 30 * index),
                   DA=compressed(form, b"/Helv 10 Tf 0 g" + b" " * (3 * MB) + str(index).encode()))
        values[f"a{index}"] = "x"
    response = fill(client, form.save(), values)
    assert response.status_code == 400 and response.json()["detail"] == fill_router.TOO_COMPLEX_MESSAGE


def test_a_shared_value_stream_is_decoded_once_and_not_kept(client, monkeypatch):
    form = FormBuilder()
    value = compressed(form, b"compartido")
    for index in range(20):
        form.field(f"a{index}", "/Tx", (20, 10 + 15 * index, 200, 22 + 15 * index), V=value)
    content = form.save()
    decoded = []
    original = pypdf.filters.decode_stream_data

    def counting(stream):
        decoded.append(stream)
        return original(stream)

    monkeypatch.setattr(pypdf.filters, "decode_stream_data", counting)
    monkeypatch.setattr(form_appearance, "decode_stream_data", counting, raising=False)
    response = read(client, content)
    assert [field["value"] for field in response.json()["fields"]] == ["compartido"] * 20
    assert len(decoded) == 1 and decoded[0].decoded_self is None


@pytest.mark.parametrize("path", ["read", "fill"])
def test_forms_are_parsed_under_the_job_limiter(client, monkeypatch, path):
    holding, seen = [], []
    parse_form = fill_router.parse_form

    @contextmanager
    def recording(megabytes, uploads=()):
        holding.append(megabytes)
        try:
            yield
        finally:
            holding.pop()

    def watched(document):
        seen.append(list(holding))
        return parse_form(document)

    monkeypatch.setattr(heavy_jobs, "heavy_job", recording)
    monkeypatch.setattr(fill_router, "parse_form", watched)
    response = read(client, sample_form()) if path == "read" else fill(client, sample_form(), {"nombre": "Ana"})
    assert response.status_code == 200, response.text
    assert seen and all(held and held[0] >= heavy_jobs.HEAVY_JOB_MIN_MB for held in seen)


def pages_sharing_content(pages: int, content: bytes, as_array=False) -> bytes:
    form = FormBuilder()
    stream = compressed(form, content)
    for index in range(pages):
        if index:
            form.page = form.writer.add_blank_page(300, 400)
            form.annots = ArrayObject()
            form.page[name("/Annots")] = form.annots
        form.page[name("/Contents")] = ArrayObject([stream]) if as_array else stream
        form.field(f"a{index}", "/Tx", (20, 300, 280, 320), V=TextStringObject("v"))
    return form.save()


@pytest.mark.parametrize("as_array", [False, True])
def test_flatten_parses_a_shared_content_stream_once(client, monkeypatch, as_array):
    parsed = []

    class Counting(form_appearance.ContentStream):
        def __init__(self, *args):
            parsed.append(1)
            super().__init__(*args)

    monkeypatch.setattr(form_appearance, "ContentStream", Counting)
    response = fill(client, pages_sharing_content(30, b"q Q", as_array), {}, flatten=True)
    assert response.status_code == 200, response.text
    assert len(parsed) == 1


def test_flatten_limits_the_page_content_it_parses(client, monkeypatch):
    monkeypatch.setattr(form_appearance, "MAX_FLATTEN_CONTENT_BYTES", 100, raising=False)
    response = fill(client, pages_sharing_content(2, b"q Q " * 100), {}, flatten=True)
    assert response.status_code == 400 and "demasiado" in response.json()["detail"]


def test_flatten_is_not_shifted_by_an_unmatched_restore(client):
    boxes = []
    for content in (b"", b"Q Q 1 0 0 1 100 -100 cm q"):
        form = FormBuilder()
        stream = DecodedStreamObject()
        stream.set_data(content)
        form.page[name("/Contents")] = form.writer._add_object(stream)
        form.field("a", "/Tx", (20, 300, 100, 320), V=TextStringObject("Hola"))
        response = fill(client, form.save(), {"a": "Adios"}, flatten=True)
        assert response.status_code == 200, response.text
        boxes.append(ink_box(response.content, forms=False))
    assert boxes[0] == boxes[1]


@pytest.mark.parametrize("flatten", [False, True])
@pytest.mark.parametrize("value, extra", [
    ("漢字", {"Ff": NumberObject(READ_ONLY)}),
    ("largo " * 40, {}),  # does not fit in its box
    ("x " * 6000, {"Ff": NumberObject(MULTILINE)}),  # longer than can be edited here
])
def test_untouched_fields_that_cannot_be_redrawn_keep_their_appearance(client, flatten, value, extra):
    form = FormBuilder()
    form.form[name("/NeedAppearances")] = BooleanObject(True)
    appearance = form.stream()
    reference = form.field("viejo", "/Tx", (20, 300, 80, 320), V=TextStringObject(value),
                           AP=DictionaryObject({name("/N"): appearance}))
    reference.get_object().update({name("/" + key): item for key, item in extra.items()})
    form.field("otro", "/Tx", (20, 260, 280, 280))
    response = fill(client, form.save(), {"otro": "nuevo"}, flatten=flatten)
    reader = reader_of(response)
    if flatten:
        assert "nuevo" in text_of(response.content)
    else:
        assert reader.trailer["/Root"]["/AcroForm"]["/NeedAppearances"] == True
        kept = widgets(reader)[0]["/AP"]["/N"].get_object()
        assert kept.get_data() == b"0 g 0 0 5 5 re f"


def test_need_appearances_is_cleared_when_everything_was_drawn(client):
    form = FormBuilder()
    form.form[name("/NeedAppearances")] = BooleanObject(True)
    form.field("a", "/Tx", (20, 300, 280, 320), V=TextStringObject("Guardado"))
    reader = reader_of(fill(client, form.save(), {}))
    assert "/NeedAppearances" not in reader.trailer["/Root"]["/AcroForm"]


def test_array_values_are_not_turned_into_text(client):
    form = FormBuilder()
    form.field("a", "/Tx", (20, 300, 280, 320), V=ArrayObject([TextStringObject("uno")] * 50))
    assert read(client, form.save()).json()["fields"][0]["value"] == ""


def test_a_value_array_shared_by_many_fields_counts_towards_the_limits(client, monkeypatch):
    monkeypatch.setattr(fill_router, "MAX_TOTAL_OPTIONS", 100)
    form = FormBuilder()
    values = form.writer._add_object(ArrayObject([TextStringObject("uno")] * 60))
    for index in range(3):
        form.field(f"a{index}", "/Ch", (20, 20 + 30 * index, 200, 40 + 30 * index), flags=MULTISELECT, V=values)
    response = read(client, form.save())
    assert response.status_code == 400 and "demasiado" in response.json()["detail"]


def test_huge_shared_objects_are_refused_or_cut_before_converting(client, monkeypatch):
    seen = []
    parse = fill_router.parse_default_appearance

    def spy(da):
        seen.append(len(da))
        return parse(da)

    monkeypatch.setattr(fill_router, "parse_default_appearance", spy)
    form = FormBuilder()
    form.field("a", "/Tx", (20, 300, 280, 320), DA=TextStringObject("/Helv 10 Tf 0 g " * 100_000))
    assert fill(client, form.save(), {"a": "x"}).status_code == 200
    assert seen and max(seen) <= fill_router.MAX_TEXT_LENGTH

    form = FormBuilder()
    form.field("a", "/Tx", (20, 300, 280, 320), MK=DictionaryObject({name("/BG"): numbers(*[0] * 1000)}))
    assert fill(client, form.save(), {"a": "x"}).status_code == 400

    monkeypatch.setattr(fill_router, "MAX_OPTIONS", 5)
    form = FormBuilder()
    states = DictionaryObject({name(f"/e{index}"): form.stream() for index in range(50)})
    form.field("b", "/Btn", (20, 300, 40, 320), AP=DictionaryObject({name("/N"): states}))
    response = read(client, form.save())
    assert response.status_code == 400 and "demasiado" in response.json()["detail"]


@pytest.mark.parametrize("function, path", [("on_states", "read"), ("on_states", "fill"), ("Box", "fill")])
def test_cancelling_stops_inside_the_widget_loops(client, monkeypatch, function, path):
    form = FormBuilder()
    if function == "on_states":
        form.button_group("talla", [str(index) for index in range(8)], RADIO, 170)
    else:
        parent = form.writer._add_object(DictionaryObject({name("/T"): TextStringObject("a"), name("/FT"): name("/Tx")}))
        for index in range(8):
            form.widget((20, 20 + 30 * index, 200, 40 + 30 * index), parent=parent)
    content = form.save()
    calls = []
    original = getattr(fill_router, function)

    def cancel_on_first(*args):
        calls.append(1)
        cancellation.cancel_job("b" * 32)
        return original(*args)

    monkeypatch.setattr(fill_router, function, cancel_on_first)
    headers = {"X-Job-Id": "b" * 32}
    if path == "read":
        response = client.post("/api/fill-forms/read", files={"file": ("f.pdf", content, "application/pdf")}, headers=headers)
    else:
        response = fill(client, content, {} if function == "on_states" else {"a": "x"}, headers=headers)
    assert response.status_code == 499
    assert len(calls) == 1


def test_multiline_size_search_takes_few_steps(client, monkeypatch):
    tried = []
    wrap = form_appearance.wrap

    def counting(text, size, room):
        tried.append(size)
        return wrap(text, size, room)

    monkeypatch.setattr(form_appearance, "wrap", counting)
    form = FormBuilder()
    form.field("a", "/Tx", (20, 20, 280, 380), flags=MULTILINE, DA=TextStringObject("/Helv 500 Tf 0 g"))
    response = fill(client, form.save(), {"a": "palabra " * 100})
    assert response.status_code == 200, response.text
    assert len(tried) <= 12

    def fits(size):
        return len(wrap("palabra " * 100, size, 256)) * size * 1.15 <= 360

    # The size chosen is still the largest half step that fits.
    chosen = max(size for size in tried if fits(size))
    assert not fits(chosen + 0.5)


@pytest.mark.parametrize("flatten", [False, True])
def test_unchanged_buttons_show_their_value(client, flatten):
    form = FormBuilder()
    form.form[name("/NeedAppearances")] = BooleanObject(True)
    reference = form.button_group("talla", ["S", "M"], RADIO, 170)
    reference.get_object()[name("/V")] = name("/M")
    response = fill(client, form.save(), {}, flatten=flatten)
    reader = reader_of(response)
    if flatten:
        drawn = reader.pages[0].get_contents().get_data()
        xobjects = reader.pages[0]["/Resources"]["/XObject"]
        used = [xobjects[key].get_data() for key in xobjects if f"{key} Do".encode() in drawn]
        assert used == [b"", b"0 g 0 0 5 5 re f"]
    else:
        assert [widget["/AS"] for widget in widgets(reader)] == ["/Off", "/M"]


def test_a_button_without_a_value_keeps_its_state(client):
    form = FormBuilder()
    form.form[name("/NeedAppearances")] = BooleanObject(True)
    appearance = DictionaryObject({name("/Yes"): form.stream(), name("/Off"): form.stream(b"")})
    form.field("a", "/Btn", (20, 300, 40, 320), AS=name("/Yes"), AP=DictionaryObject({name("/N"): appearance}))
    reader = reader_of(fill(client, form.save(), {}))
    assert widgets(reader)[0]["/AS"] == "/Yes"


def undrawable_form(value: str, extra: dict) -> bytes:
    """An untouched field with a value, no appearance, and another to fill."""
    form = FormBuilder()
    reference = form.field("viejo", "/Tx", (20, 300, 80, 320), V=TextStringObject(value), TU=TextStringObject("Antiguo"))
    reference.get_object().update({name("/" + key): item for key, item in extra.items()})
    form.field("otro", "/Tx", (20, 260, 280, 280))
    return form.save()


UNDRAWABLE = [
    ("漢字", {"Ff": NumberObject(READ_ONLY)}),
    ("largo " * 40, {}),  # does not fit in its box
    ("x " * 6000, {"Ff": NumberObject(MULTILINE)}),  # longer than can be edited here
]


@pytest.mark.parametrize("value, extra", UNDRAWABLE)
def test_flatten_refuses_to_drop_a_field_it_cannot_draw(client, documents_dir, value, extra):
    response = fill(client, undrawable_form(value, extra), {"otro": "nuevo"}, flatten=True)
    assert response.status_code == 400, response.text
    assert "Antiguo" in response.json()["detail"] and "aplan" in response.json()["detail"]
    assert not list(documents_dir.iterdir())


@pytest.mark.parametrize("value, extra", UNDRAWABLE)
def test_an_undrawable_field_is_left_alone_without_flattening(client, value, extra):
    response = fill(client, undrawable_form(value, extra), {"otro": "nuevo"})
    assert response.status_code == 200, response.text


def test_flatten_ignores_a_hidden_field_it_cannot_draw(client):
    content = undrawable_form("漢字", {"F": NumberObject(2)})
    response = fill(client, content, {"otro": "nuevo"}, flatten=True)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("content", [b"q " * 2000, b"Q " * 2000])
def test_flatten_limits_the_operators_it_adds_to_balance_pages(client, documents_dir, content):
    # A small shared stream would otherwise be answered with output on every page.
    response = fill(client, pages_sharing_content(200, content), {}, flatten=True)
    assert response.status_code == 400 and "demasiado" in response.json()["detail"]
    assert not list(documents_dir.iterdir())


@pytest.mark.parametrize("flatten", [False, True])
@pytest.mark.parametrize("value", [TextStringObject("Yes"), name("/Si")])
def test_a_ticked_box_with_an_odd_value_stays_ticked(client, value, flatten):
    form = FormBuilder()
    form.form[name("/NeedAppearances")] = BooleanObject(True)
    appearance = DictionaryObject({name("/Yes"): form.stream(), name("/Off"): form.stream(b"")})
    form.field("a", "/Btn", (20, 300, 40, 320), V=value, AS=name("/Yes"),
               AP=DictionaryObject({name("/N"): appearance}))
    response = fill(client, form.save(), {}, flatten=flatten)
    if flatten:
        assert ink_box(response.content) is not None
    else:
        assert widgets(reader_of(response))[0]["/AS"] == "/Yes"


@pytest.mark.parametrize("broken", [False, True])
def test_a_bad_appearance_stream_is_decoded_only_once(client, monkeypatch, broken):
    form = FormBuilder()
    form.form[name("/DA")] = compressed(form, b"/Helv 10 Tf 0 g" + b" " * 200)
    form.form[name("/NeedAppearances")] = BooleanObject(True)  # draw without flattening
    for index in range(20):
        form.field(f"a{index}", "/Tx", (20, 10 + 15 * index, 200, 22 + 15 * index), V=TextStringObject("x"))
    content = form.save()
    decoded = []
    original = pypdf.filters.decode_stream_data

    def counting(stream):
        decoded.append(stream)
        if broken:
            raise ValueError("damaged stream")
        return original(stream)

    monkeypatch.setattr(form_appearance, "decode_stream_data", counting)
    monkeypatch.setattr(fill_router, "MAX_STREAM_BYTES", 100)
    response = fill(client, content, {})
    assert len(decoded) == 1
    if broken:
        assert response.status_code == 200, response.text
    else:
        assert response.status_code == 400 and response.json()["detail"] == fill_router.TOO_COMPLEX_MESSAGE


# (stored /V, the state the box shows, what /read must say)
SHOWN_BOXES = [
    (TextStringObject("Yes"), "/Yes", True),
    (TextStringObject("Yes"), "/Off", False),
    (name("/Si"), "/Yes", True),
    (name("/Si"), "/Off", False),
    (None, "/Yes", True),
]


@pytest.mark.parametrize("value, shown, ticked", SHOWN_BOXES)
def test_read_reports_a_box_with_an_unusable_value_as_it_is_shown(client, value, shown, ticked):
    form = FormBuilder()
    appearance = DictionaryObject({name("/Yes"): form.stream(), name("/Off"): form.stream(b"")})
    extra = {} if value is None else {"V": value}
    form.field("a", "/Btn", (20, 300, 40, 320), AS=name(shown), AP=DictionaryObject({name("/N"): appearance}), **extra)

    response = read(client, form.save())

    assert response.status_code == 200, response.text
    assert response.json()["fields"][0]["value"] is ticked


def test_read_reports_the_shown_radio_when_the_value_is_not_a_name(client):
    form = FormBuilder()
    form.button_group("r", ["a", "b"], RADIO, 300)
    group = form.fields[0].get_object()
    group[name("/V")] = TextStringObject("b")
    group["/Kids"][1].get_object()[name("/AS")] = name("/b")
    content = form.save()

    assert read(client, content).json()["fields"][0]["value"] == "b"
    # It can then be cleared like any other chosen button.
    cleared = reader_of(fill(client, content, {"r": ""}))
    assert [widget["/AS"] for widget in widgets(cleared)] == ["/Off", "/Off"]


def test_a_box_with_an_unusable_value_can_be_unticked(client):
    form = FormBuilder()
    appearance = DictionaryObject({name("/Yes"): form.stream(), name("/Off"): form.stream(b"")})
    form.field("a", "/Btn", (20, 300, 40, 320), V=TextStringObject("Yes"), AS=name("/Yes"),
               AP=DictionaryObject({name("/N"): appearance}))

    response = fill(client, form.save(), {"a": False})

    assert widgets(reader_of(response))[0]["/AS"] == "/Off"
