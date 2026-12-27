"""Fill the AcroForm fields of a PDF and optionally flatten them.

Fields are found from the widgets on the pages, following each widget's
/Parent chain (bounded, so a looping or endless tree cannot hang the server);
/Kids is never walked. Only fields the user changed get a new appearance, so
everything else looks exactly as it did.
"""
from dataclasses import dataclass, field as dataclass_field
from itertools import islice
from pathlib import Path
import unicodedata

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    StreamObject,
    TextStringObject,
)

from app import cancellation, heavy_jobs
from app.errors import processing_error
from app.form_appearance import (
    AppearanceFactory,
    Box,
    DoesNotFit,
    flatten_page,
    get,
    parse_default_appearance,
)
from app.heavy_jobs import job_estimate_mb
from app.pdf_helpers import open_pdf_reader, parse_user_json
from app.uploads import (
    check_upload_sizes,
    clean_base_name,
    clean_output_name,
    file_download,
    upload_size,
    write_pdf_to_file,
)


router = APIRouter()


# Limits against hostile forms.
MAX_ANNOTATIONS = 100_000  # looked at, counting a shared list once per page
MAX_WIDGETS = 5000
MAX_FIELD_DEPTH = 32
MAX_NAME_LENGTH = 500
MAX_OPTIONS = 1000  # per field
MAX_TOTAL_OPTIONS = 20_000
MAX_TEXT_LENGTH = 10_000
# Characters drawn in one request (a value repeated on many widgets counts each time).
MAX_DRAWN_CHARACTERS = 500_000

# Field flags (/Ff).
READ_ONLY = 1
MULTILINE = 1 << 12
PASSWORD = 1 << 13
NO_TOGGLE_TO_OFF = 1 << 14
RADIO = 1 << 15
PUSHBUTTON = 1 << 16
COMBO = 1 << 17
EDITABLE = 1 << 18
FILE_SELECT = 1 << 20
MULTISELECT = 1 << 21
COMB = 1 << 24

NO_FORM_MESSAGE = "Este PDF no tiene campos de formulario que se puedan rellenar."
XFA_MESSAGE = (
    "Este PDF usa un formulario XFA (dinámico), que no se puede rellenar aquí. "
    "Ábrelo con Adobe Acrobat Reader."
)
TOO_COMPLEX_MESSAGE = "El formulario tiene demasiados elementos o está dañado."
READ_ERROR_MESSAGE = "No se pudo leer el formulario del PDF."
FILL_ERROR_MESSAGE = "No se pudo rellenar el formulario."


def bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=detail)


@dataclass
class FormField:
    name: str
    label: str
    kind: str  # text, multiline, checkbox, radio or choice
    flags: int
    page: int
    max_length: int | None = None
    # (export value, label shown to the user)
    options: list[tuple[str, str]] = dataclass_field(default_factory=list)
    value: object = ""
    read_only: bool = False
    # The field dictionaries that hold the value, and (widget, its /Parent chain).
    nodes: dict = dataclass_field(default_factory=dict)
    widgets: list = dataclass_field(default_factory=list)


@dataclass
class ParsedForm:
    form: DictionaryObject
    fields: dict[str, FormField]
    signed: bool = False


def inherited(chain: list, key: str, default=None):
    for node in chain:
        if key in node:
            return node[key]
    return default


def pdf_text(value) -> str:
    """A field value or option as text; long values may be stored as streams."""
    if value is None:
        return ""
    value = value.get_object()
    if isinstance(value, StreamObject):
        return value.get_data()[:MAX_TEXT_LENGTH * 2 + 2].decode("latin-1")
    if isinstance(value, bytes):
        return value.decode("latin-1")
    return str(value)


def field_chain(widget: DictionaryObject) -> list[DictionaryObject]:
    """The widget followed by its parents; a loop or an endless chain is refused."""
    chain, seen = [widget], {id(widget)}
    while "/Parent" in chain[-1]:
        parent = chain[-1]["/Parent"]
        if not isinstance(parent, DictionaryObject) or id(parent) in seen or len(chain) >= MAX_FIELD_DEPTH:
            raise bad_request(TOO_COMPLEX_MESSAGE)
        seen.add(id(parent))
        chain.append(parent)
    return chain


def on_states(widget: DictionaryObject) -> list[str]:
    appearance = get(widget, "/AP")
    normal = get(appearance, "/N") if isinstance(appearance, DictionaryObject) else None
    if not isinstance(normal, DictionaryObject) or isinstance(normal, StreamObject):
        return []
    return [str(key)[1:] for key in normal if str(key) != "/Off"]


def kid_index(node: DictionaryObject, widget: DictionaryObject) -> int | None:
    kids = get(node, "/Kids")
    reference = widget.indirect_reference
    if kids is None or reference is None:
        return None
    for index, kid in enumerate(islice(kids, MAX_WIDGETS)):
        if getattr(kid, "idnum", None) == reference.idnum:
            return index
    return None


def choice_options(chain: list) -> list[tuple[str, str]]:
    raw = inherited(chain, "/Opt")
    if not isinstance(raw, ArrayObject):
        return []
    if len(raw) > MAX_OPTIONS:
        raise bad_request(TOO_COMPLEX_MESSAGE)
    options = []
    for item in raw:
        item = item.get_object()
        if isinstance(item, ArrayObject) and len(item) >= 2:
            export, label = pdf_text(item[0]), pdf_text(item[1])
        else:
            export = label = pdf_text(item)
        options.append((export[:MAX_NAME_LENGTH], label[:MAX_NAME_LENGTH]))
    return options


def parse_form(document) -> ParsedForm:
    """The fillable fields of a PdfReader or PdfWriter, in page order."""
    root = document.trailer["/Root"] if isinstance(document, PdfReader) else document.root_object
    form = get(root, "/AcroForm")
    if not isinstance(form, DictionaryObject):
        raise bad_request(NO_FORM_MESSAGE)
    fields: dict[str, FormField] = {}
    signed = False
    annotation_count = widget_count = option_count = 0
    for page_index, page in enumerate(document.pages):
        cancellation.raise_if_cancelled()
        annotations = get(page, "/Annots")
        if not isinstance(annotations, ArrayObject):
            continue
        annotation_count += len(annotations)
        if annotation_count > MAX_ANNOTATIONS:
            raise bad_request(TOO_COMPLEX_MESSAGE)
        for reference in annotations:
            widget = reference.get_object()
            if not isinstance(widget, DictionaryObject) or get(widget, "/Subtype") != "/Widget":
                continue
            widget_count += 1
            if widget_count > MAX_WIDGETS:
                raise bad_request(TOO_COMPLEX_MESSAGE)
            chain = field_chain(widget)
            named = [node for node in chain if "/T" in node]
            field_type = inherited(chain, "/FT")
            if field_type == "/Sig":
                signed = signed or inherited(chain, "/V") is not None
                continue
            flags = int(inherited(chain, "/Ff", 0))
            if not named or field_type not in ("/Tx", "/Btn", "/Ch") or (field_type == "/Btn" and flags & PUSHBUTTON):
                continue
            name = ".".join(pdf_text(node["/T"])[:MAX_NAME_LENGTH + 1] for node in reversed(named))
            if len(name) > MAX_NAME_LENGTH:
                raise bad_request(TOO_COMPLEX_MESSAGE)
            field = fields.get(name)
            if field is None:
                label = pdf_text(inherited(chain, "/TU")).strip() or name
                field = FormField(name, label[:MAX_NAME_LENGTH], "text", flags, page_index + 1)
                field.read_only = bool(flags & READ_ONLY)
                _describe(field, field_type, chain)
                option_count += len(field.options)
                fields[name] = field
            node = named[0]
            field.nodes[id(node)] = node
            field.widgets.append((widget, chain))
            if field.kind in ("checkbox", "radio"):
                _add_button_widget(field, widget, chain, node)
                option_count += 1
            if option_count > MAX_TOTAL_OPTIONS or len(field.options) > MAX_OPTIONS:
                raise bad_request(TOO_COMPLEX_MESSAGE)
    for field in fields.values():
        if field.kind in ("checkbox", "radio"):
            _finish_button(field)
    return ParsedForm(form, fields, signed)


def _describe(field: FormField, field_type: str, chain: list) -> None:
    raw = inherited(chain, "/V")
    if field_type == "/Tx":
        field.kind = "multiline" if field.flags & MULTILINE else "text"
        value = pdf_text(raw).replace("\r\n", "\n").replace("\r", "\n")
        max_length = inherited(chain, "/MaxLen")
        if isinstance(max_length, NumberObject) and max_length > 0:
            field.max_length = int(max_length)
        # File pickers and huge values cannot be edited here.
        if field.flags & FILE_SELECT or len(value) > MAX_TEXT_LENGTH:
            field.read_only = True
        field.value = value[:MAX_TEXT_LENGTH]
    elif field_type == "/Ch":
        field.kind = "choice"
        field.options = choice_options(chain)
        values = raw.get_object() if raw is not None else None
        values = list(values) if isinstance(values, ArrayObject) else [] if values is None else [values]
        values = [pdf_text(value)[:MAX_NAME_LENGTH] for value in values[:MAX_OPTIONS]]
        if field.flags & MULTISELECT and not field.flags & COMBO:
            field.value = values
        else:
            field.value = values[0] if values else ""
    else:
        field.kind = "radio" if field.flags & RADIO else "checkbox"
        state = str(raw) if isinstance(raw, NameObject) else ""
        field.value = state[1:] if state not in ("", "/Off") else ""


def _add_button_widget(field: FormField, widget: DictionaryObject, chain: list, node: DictionaryObject) -> None:
    states = on_states(widget)
    if not states:
        # No appearance to say what "on" is called: one is drawn when filling.
        states = ["Yes" if field.kind == "checkbox" else str(len(field.widgets) - 1)]
    known = {value for value, _ in field.options}
    labels = inherited(chain, "/Opt")
    index = kid_index(node, widget) if isinstance(labels, ArrayObject) else None
    for state in states:
        if state in known:
            continue
        label = state
        if isinstance(labels, ArrayObject) and index is not None and index < len(labels):
            label = pdf_text(labels[index])
        field.options.append((state[:MAX_NAME_LENGTH], label[:MAX_NAME_LENGTH]))


def _finish_button(field: FormField) -> None:
    # A check box whose widgets have different "on" values picks one of them.
    if field.kind == "checkbox" and len(field.options) > 1:
        field.kind = "radio"
    if field.kind == "checkbox":
        field.value = bool(field.value)


def read_form(file: UploadFile) -> tuple[PdfReader, ParsedForm, bool]:
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise bad_request("El archivo debe ser un PDF.")
    check_upload_sizes([file])
    try:
        reader = open_pdf_reader(file.file)
        root = reader.trailer["/Root"]
        form = get(root, "/AcroForm")
        xfa = isinstance(form, DictionaryObject) and "/XFA" in form
        # A dynamic XFA form has only a "please wait" page for other viewers.
        if xfa and get(root, "/NeedsRendering", False) == True:
            raise bad_request(XFA_MESSAGE)
        try:
            parsed = parse_form(reader)
        except HTTPException as error:
            if xfa and error.detail == NO_FORM_MESSAGE:
                raise bad_request(XFA_MESSAGE) from None
            raise
        if not parsed.fields:
            raise bad_request(XFA_MESSAGE if xfa else NO_FORM_MESSAGE)
    except HTTPException:
        raise
    except Exception as error:
        raise processing_error(READ_ERROR_MESSAGE, error) from error
    return reader, parsed, xfa


def check_drawable(text: str, label: str) -> None:
    """Helvetica in WinAnsi covers Western European text; anything else would be
    drawn wrong or not at all, so it is refused."""
    missing = []
    for char in text:
        if char == "\n":
            continue
        try:
            char.encode("cp1252")
            drawable = unicodedata.category(char) != "Cc"
        except UnicodeEncodeError:
            drawable = False
        if not drawable and char not in missing:
            missing.append(char)
    if missing:
        shown = " ".join(char if char.isprintable() else f"U+{ord(char):04X}" for char in missing[:8])
        raise bad_request(
            f"El campo «{label}» tiene caracteres que no se pueden escribir en el PDF: {shown}. "
            "Usa letras latinas (se admiten acentos, ñ y €)."
        )


def new_value(field: FormField, value):
    """The submitted value, checked and in the same shape as field.value."""
    invalid = bad_request(f"El valor del campo «{field.label}» no es válido.")
    if field.kind == "checkbox":
        if not isinstance(value, bool):
            raise invalid
        return value
    if field.kind == "choice" and isinstance(field.value, list):
        if not isinstance(value, list) or len(value) > MAX_OPTIONS or not all(isinstance(v, str) for v in value):
            raise invalid
        allowed = {export for export, _ in field.options}
        if any(v not in allowed and v not in field.value for v in value):
            raise invalid
        return list(dict.fromkeys(value))
    if not isinstance(value, str):
        raise invalid
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if field.kind == "radio":
        if value == "":
            if field.flags & NO_TOGGLE_TO_OFF and field.value:
                raise invalid
        elif value not in {export for export, _ in field.options}:
            raise invalid
        return value
    if field.kind != "multiline" and "\n" in value:
        raise bad_request(f"El campo «{field.label}» solo admite una sola línea.")
    limit = min(field.max_length or MAX_TEXT_LENGTH, MAX_TEXT_LENGTH)
    if len(value) > limit and value != field.value:
        raise bad_request(f"El campo «{field.label}» admite como máximo {limit} caracteres.")
    if field.kind == "choice" and value and not field.flags & EDITABLE:
        if value != field.value and value not in {export for export, _ in field.options}:
            raise invalid
    return value


def parse_values(values: str, parsed: ParsedForm) -> dict[str, object]:
    """The fields whose value changes, by name."""
    message = "Los valores del formulario no son válidos."
    data = parse_user_json(values, message)
    if not isinstance(data, dict) or len(data) > MAX_WIDGETS:
        raise bad_request(message)
    changes = {}
    for name, value in data.items():
        field = parsed.fields.get(name)
        if field is None:
            raise bad_request(f"El campo «{name[:80]}» no existe en este PDF.")
        value = new_value(field, value)
        if value == field.value:
            continue
        if field.read_only:
            raise bad_request(f"El campo «{field.label}» es de solo lectura.")
        changes[name] = value
    return changes


def button_state(field: FormField) -> str:
    """The "on" name of the chosen button, or "" for none."""
    if field.kind == "checkbox":
        return field.options[0][0] if field.value else ""
    return field.value


def set_value(field: FormField, value) -> None:
    for node in field.nodes.values():
        for key in ("/V", "/RV", "/I"):
            node.pop(key, None)
        if field.kind in ("checkbox", "radio"):
            node[NameObject("/V")] = NameObject("/" + (button_state(field) or "Off"))
        elif isinstance(value, list):
            node[NameObject("/V")] = ArrayObject(TextStringObject(item) for item in value)
            exports = [export for export, _ in field.options]
            node[NameObject("/I")] = ArrayObject(
                NumberObject(index) for index in sorted(exports.index(item) for item in value if item in exports)
            )
        else:
            node[NameObject("/V")] = TextStringObject(value.replace("\n", "\r"))
    # A widget below the field must not keep a value of its own.
    for _, chain in field.widgets:
        for node in chain:
            if id(node) in field.nodes:
                break
            node.pop("/V", None)


def draw_button(factory: AppearanceFactory, field: FormField, redraw: bool) -> None:
    """Set each widget's state, drawing the ones that bring no appearance."""
    selected = button_state(field)
    for index, (widget, chain) in enumerate(field.widgets):
        states = on_states(widget)
        if not states:
            state = "Yes" if field.kind == "checkbox" else str(index)
            box = Box(widget)
            normal = DictionaryObject({
                NameObject("/" + state): factory.button(box, True, field.kind == "radio"),
                NameObject("/Off"): factory.button(box, False, field.kind == "radio"),
            })
            widget[NameObject("/AP")] = DictionaryObject({NameObject("/N"): normal})
            states = [state]
        elif not redraw and "/AS" in widget:
            continue
        current = selected if selected in states else "Off"
        widget[NameObject("/AS")] = NameObject("/" + current)


def draw_text(factory: AppearanceFactory, field: FormField, form: DictionaryObject, budget: list[int]) -> None:
    """New appearances for a text or choice field, from its current value."""
    labels = dict(field.options)
    if field.kind == "choice" and not field.flags & COMBO:
        chosen = field.value if isinstance(field.value, list) else [field.value] if field.value else []
        shown = [label for _, label in field.options]
        exports = [export for export, _ in field.options]
        selected = sorted({exports.index(item) for item in chosen if item in exports})
        characters = sum(map(len, shown))
    else:
        text = labels.get(field.value, field.value) if field.kind == "choice" else field.value
        shown = [text]
        characters = len(text)
    for text in shown:
        check_drawable(text, field.label)
    for widget, chain in field.widgets:
        cancellation.raise_if_cancelled()
        budget[0] -= characters + 1
        if budget[0] < 0:
            raise bad_request("Hay demasiado texto que escribir en este formulario.")
        size, color = parse_default_appearance(pdf_text(inherited(chain, "/DA", get(form, "/DA"))))
        quadding = int(inherited(chain, "/Q", get(form, "/Q", 0)))
        box = Box(widget)
        if box.width <= 0 or box.height <= 0:
            continue
        try:
            if field.kind == "choice" and not field.flags & COMBO:
                appearance, top = factory.listbox(box, shown, selected, size, color)
                for node in field.nodes.values():
                    node[NameObject("/TI")] = NumberObject(top)
            else:
                text = "*" * len(shown[0]) if field.flags & PASSWORD else shown[0]
                if field.kind == "multiline":
                    appearance = factory.multiline(box, text, size, color, quadding)
                elif field.flags & COMB and field.max_length and field.kind == "text" and len(text) <= field.max_length:
                    appearance = factory.comb(box, text, size, color, field.max_length)
                else:
                    appearance = factory.single_line(box, text, size, color, quadding)
        except DoesNotFit:
            raise bad_request(f"El texto no cabe en el campo «{field.label}». Acórtalo.") from None
        widget[NameObject("/AP")] = DictionaryObject({NameObject("/N"): appearance})


def has_appearance(field: FormField) -> bool:
    return all(isinstance(get(widget, "/AP"), DictionaryObject) and "/N" in widget["/AP"] for widget, _ in field.widgets)


def fill_document(writer: PdfWriter, changes: dict[str, object], flatten: bool) -> None:
    parsed = parse_form(writer)
    form = parsed.form
    # Set when the file relies on the viewer to draw the values.
    stale = get(form, "/NeedAppearances", False) == True
    factory = AppearanceFactory(writer)
    budget = [MAX_DRAWN_CHARACTERS]
    for name, field in parsed.fields.items():
        cancellation.raise_if_cancelled()
        changed = name in changes
        if changed:
            field.value = changes[name]
            set_value(field, field.value)
        if field.kind in ("checkbox", "radio"):
            draw_button(factory, field, changed)
        elif changed or ((stale or (flatten and not has_appearance(field))) and field.value):
            draw_text(factory, field, form, budget)

    if flatten:
        default_resources = get(form, "/DR")
        for page in writer.pages:
            cancellation.raise_if_cancelled()
            flatten_page(writer, page, default_resources)
        del writer.root_object[NameObject("/AcroForm")]
    else:
        # The appearances are drawn here; a viewer must not redo them. XFA
        # would be shown instead of these values by Acrobat.
        for key in ("/NeedAppearances", "/XFA"):
            form.pop(key, None)
    # Usage-rights signatures break on any change and make Acrobat complain.
    for key in ("/Perms", "/NeedsRendering"):
        writer.root_object.pop(key, None)


@router.post("/api/fill-forms/read")
def read_fields(file: UploadFile = File(...)):
    try:
        reader, parsed, xfa = read_form(file)
        fields = []
        for field in parsed.fields.values():
            fields.append({
                "name": field.name,
                "label": field.label,
                "type": field.kind,
                "page": field.page,
                "value": field.value,
                "read_only": field.read_only,
                "max_length": field.max_length,
                "options": [{"value": value, "label": label} for value, label in field.options],
                "multi": field.kind == "choice" and isinstance(field.value, list),
                "editable": field.kind == "choice" and bool(field.flags & EDITABLE),
                "password": bool(field.flags & PASSWORD) and field.kind == "text",
                "can_clear": not (field.kind == "radio" and field.flags & NO_TOGGLE_TO_OFF and field.value),
            })
        return {"pages": len(reader.pages), "fields": fields, "xfa": xfa, "signed": parsed.signed}
    finally:
        file.file.close()


@router.post("/api/fill-forms")
def fill_forms(
    request: Request,
    file: UploadFile = File(...),
    values: str = Form("{}"),
    flatten: bool = Form(False),
    output_name: str = Form(""),
):
    writer = None
    try:
        reader, parsed, _ = read_form(file)
        changes = parse_values(values, parsed)
        with cancellation.cancellable_job(request), heavy_jobs.heavy_job(
            job_estimate_mb("fill-forms", upload_size(file)), [file]
        ):
            writer = PdfWriter(clone_from=reader)
            fill_document(writer, changes, flatten)
            writer.compress_identical_objects(remove_duplicates=False, remove_unreferenced=True)
            cancellation.raise_if_cancelled()
            output_path = write_pdf_to_file(writer)
    except HTTPException:
        raise
    except Exception as error:
        raise processing_error(FILL_ERROR_MESSAGE, error) from error
    finally:
        if writer is not None:
            writer.close()
        file.file.close()

    if output_name.strip():
        filename = clean_output_name(output_name)
    else:
        filename = clean_output_name(clean_base_name(Path(file.filename).stem, "documento") + "-rellenado")
    return file_download(output_path, filename)
