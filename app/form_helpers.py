"""Form fields for tools that copy pages into a new PDF (split, organizer).

PdfWriter.add_page copies each page's widgets but neither the form (/AcroForm)
nor the parents of the widgets, so the fields lose their names and values.
The form is rebuilt from the widgets that are on the new pages, so nothing
from the pages left out comes along.
"""
from pypdf import PageObject, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject

from app.errors import logger


# What a field (not a widget) carries. /Kids and /Parent are rebuilt; scripts
# (/AA) are not carried over.
FIELD_KEYS = ("/FT", "/T", "/TU", "/TM", "/Ff", "/V", "/DV", "/DA", "/Q", "/MaxLen", "/Opt", "/DS", "/RV")
# Of those, the ones a widget must not keep once it hangs from a field.
FIELD_ONLY_KEYS = ("/FT", "/T", "/TU", "/TM", "/Ff", "/V", "/DV", "/Opt")
# /XFA and /CO (calculation order) describe the whole original document.
FORM_KEYS = ("/DA", "/DR", "/Q", "/NeedAppearances")
MAX_FIELD_DEPTH = 32


def drop_signature_values(pages: list[PageObject]) -> None:
    """Call with the source pages before adding them to the writer.

    A signature does not survive the pages being rewritten, and its value can
    point at other pages or at the whole document (/Reference /Data), which
    would be copied along. It is removed from the reader's objects, so there is
    nothing to copy.
    """
    try:
        for page in pages:
            annotations = page.get("/Annots")
            for annotation in annotations.get_object() if annotations is not None else []:
                widget = annotation.get_object()
                if not isinstance(widget, DictionaryObject) or widget.get("/Subtype") != "/Widget":
                    continue
                chain = _field_chain(widget)
                if next((field["/FT"] for field in chain if "/FT" in field), None) != "/Sig":
                    continue
                for field in chain:
                    field.pop("/V", None)
                    field.pop("/DV", None)
    except Exception as error:
        logger.warning("Could not remove the signature values: %s", error)


def _field_chain(widget: DictionaryObject) -> list[DictionaryObject]:
    """The widget followed by its parents."""
    chain = [widget]
    while "/Parent" in chain[-1] and len(chain) < MAX_FIELD_DEPTH:
        chain.append(chain[-1]["/Parent"].get_object())
    return chain


def keep_form_fields(writer: PdfWriter, sources: list[PageObject]) -> None:
    """Like _rebuild_form, but a damaged form only loses its fields: the pages
    are still worth returning."""
    try:
        _rebuild_form(writer, sources)
    except Exception as error:
        logger.warning("Could not keep the form fields: %s", error)


def _rebuild_form(writer: PdfWriter, sources: list[PageObject]) -> None:
    """Give `writer` the form fields of its pages, once all of them are added.

    sources[i] is the page that writer.pages[i] was copied from. A page added
    twice gets widgets of its own that belong to the same fields.
    """
    if not sources or sources[0].pdf is None:
        return
    form = sources[0].pdf.trailer["/Root"].get("/AcroForm")
    if form is None:
        return
    form = form.get_object()

    roots: dict[str, dict] = {}
    used: set[int] = set()
    for page, source in zip(writer.pages, sources):
        annotations = page.get("/Annots")
        originals = source.get("/Annots")
        if annotations is None or originals is None:
            continue
        annotations, originals = annotations.get_object(), originals.get_object()
        if len(annotations) != len(originals):
            continue
        kept = ArrayObject()
        for annotation, original in zip(annotations, originals):
            widget = annotation.get_object()
            original = original.get_object()
            if not isinstance(widget, DictionaryObject) or widget.get("/Subtype") != "/Widget":
                kept.append(annotation)
                continue
            reference = widget.indirect_reference
            if reference is None or reference.idnum in used:
                # Copied before anything is changed below, which happens once
                # every page has been visited.
                widget = DictionaryObject(widget)
                reference = writer._add_object(widget)
            used.add(reference.idnum)
            widget[NameObject("/P")] = page.indirect_reference
            kept.append(reference)
            _add_to_tree(roots, original, reference)
        page[NameObject("/Annots")] = kept

    fields = ArrayObject(_build_field(writer, node, None, None) for node in roots.values())
    if not fields:
        return
    new_form = DictionaryObject({NameObject("/Fields"): fields})
    for key in FORM_KEYS:
        if key in form:
            new_form[NameObject(key)] = form.raw_get(key).clone(writer)
    writer.root_object[NameObject("/AcroForm")] = writer._add_object(new_form)


def _add_to_tree(roots: dict, original: DictionaryObject, widget) -> None:
    """File a widget under its field, following the source widget's parents."""
    chain = _field_chain(original)
    # A widget without name or type is only the appearance of its parent.
    if "/T" not in original and "/FT" not in original:
        chain = chain[1:]
    if not chain or "/T" not in chain[-1]:
        return
    nodes = roots
    for source in reversed(chain):
        name = str(source.get("/T", ""))
        node = nodes.setdefault(name, {"source": source, "widgets": [], "children": {}})
        nodes = node["children"]
    node["widgets"].append((widget, _kid_index(node["source"], original)))


def _kid_index(field: DictionaryObject, widget: DictionaryObject) -> int:
    """Position of a widget among its field's /Kids; 0 if it is the field."""
    reference = widget.indirect_reference
    kids = field.get("/Kids")
    for index, kid in enumerate(kids.get_object() if kids is not None and reference is not None else []):
        if getattr(kid, "idnum", None) == reference.idnum:
            return index
    return 0


def _build_field(writer: PdfWriter, node: dict, parent, inherited_type):
    source = node["source"]
    field_type = source.get("/FT", inherited_type)
    # Signature values are never cloned (see drop_signature_values).
    skipped = ("/V", "/DV") if field_type == "/Sig" else ()
    attributes = {
        key: source.raw_get(key).clone(writer) for key in FIELD_KEYS if key in source and key not in skipped
    }

    # One widget and no sub-fields: field and widget are the same dictionary.
    merged = len(node["widgets"]) == 1 and not node["children"]
    if merged:
        reference = node["widgets"][0][0]
        field = reference.get_object()
    else:
        field = DictionaryObject()
        reference = writer._add_object(field)
    for key, value in attributes.items():
        field.setdefault(NameObject(key), value)
    # A button's /Opt holds one export value per widget, in the order of /Kids,
    # so it has to follow the widgets that are left.
    if field_type == "/Btn" and "/Opt" in attributes:
        options = attributes["/Opt"].get_object()
        indexes = [index for _, index in node["widgets"]]
        if indexes and not node["children"] and max(indexes) < len(options):
            field[NameObject("/Opt")] = ArrayObject(options[index] for index in indexes)
        else:
            field.pop("/Opt", None)
    for key in skipped:
        field.pop(key, None)
    if parent is None:
        field.pop("/Parent", None)
    else:
        field[NameObject("/Parent")] = parent

    if not merged:
        kids = ArrayObject()
        for widget_reference, _ in node["widgets"]:
            widget = widget_reference.get_object()
            for key in FIELD_ONLY_KEYS:
                widget.pop(key, None)
            widget[NameObject("/Parent")] = reference
            kids.append(widget_reference)
        for child in node["children"].values():
            kids.append(_build_field(writer, child, reference, field_type))
        field[NameObject("/Kids")] = kids
    return reference
