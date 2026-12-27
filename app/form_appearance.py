"""Appearance streams for form widgets, and stamping them onto the page.

pypdf can write field values, but what a viewer shows is each widget's
appearance stream. They are drawn here with the standard Helvetica font in
WinAnsi (cp1252) encoding, so nothing is embedded and every viewer shows the
same thing. Text that does not fit is an error, never silently cut off.
"""
import math

from pypdf import PageObject, PdfWriter
from pypdf.filters import decode_stream_data
from pypdf.generic import (
    ArrayObject,
    ContentStream,
    DecodedStreamObject,
    DictionaryObject,
    EncodedStreamObject,
    FloatObject,
    NameObject,
    StreamObject,
)

from app import cancellation
from app.helvetica import HELVETICA_CAP_HEIGHT, HELVETICA_DESCENDER, helvetica_width
from app.pdf_helpers import pdf_number


MIN_FONT_SIZE = 4
AUTO_FONT_SIZE = 12
LINE_HEIGHT = 1.15
TEXT_HEIGHT = HELVETICA_CAP_HEIGHT + HELVETICA_DESCENDER
# Widget flags that keep it off the screen: Hidden and NoView.
HIDDEN_FLAGS = 2 | 32
MAX_NUMBERS = 16  # a rectangle, matrix or color needs at most 6
# Limits on the page content that flattening reads to balance q and Q: the
# decoded bytes of the distinct streams, and the parts of /Contents arrays
# added up over all pages.
MAX_FLATTEN_CONTENT_BYTES = 10_000_000
MAX_FLATTEN_CONTENT_PARTS = 100_000
# q and Q operators that flattening may add, over all pages, to balance content
# that leaves them unmatched: a shared stream is balanced again on every page.
MAX_FLATTEN_BALANCE_OPERATORS = 100_000


class DoesNotFit(Exception):
    """The value cannot be drawn inside its widget at a readable size."""


class PageContentTooLarge(Exception):
    """The pages to flatten hold more content than is reasonable to read."""


def stream_data(stream: StreamObject) -> bytes:
    """The decoded bytes of a stream. Unlike stream.get_data(), they are not
    kept in the stream, so many streams do not add up in memory."""
    if isinstance(stream, EncodedStreamObject) and stream.decoded_self is None:
        return decode_stream_data(stream)
    return stream.get_data()


def get(dictionary: DictionaryObject, key: str, default=None):
    """dictionary.get() leaves an indirect reference unresolved; this does not."""
    return dictionary[key] if key in dictionary else default


def _numbers(value) -> list[float]:
    items = value.get_object() if value is not None else []
    if len(items) > MAX_NUMBERS:
        raise ValueError("Too many numbers in a form widget")
    numbers = [float(item.get_object()) for item in items]
    if not all(math.isfinite(number) for number in numbers):
        raise ValueError("Non-finite number in a form widget")
    return numbers


def _dictionary(value) -> DictionaryObject:
    value = value.get_object() if value is not None else None
    return value if isinstance(value, DictionaryObject) else DictionaryObject()


def _color(components: list[float], stroke: bool = False) -> str:
    operator = {1: "g", 3: "rg", 4: "k"}.get(len(components))
    if operator is None:
        return ""
    return " ".join(map(pdf_number, components)) + " " + (operator.upper() if stroke else operator)


def parse_default_appearance(da: str) -> tuple[float, str]:
    """(font size, text color operator) of a /DA string; size 0 is automatic."""
    tokens = da.split()
    size, color = 0.0, "0 g"
    for index, token in enumerate(tokens):
        try:
            if token == "Tf" and index >= 1:
                value = float(tokens[index - 1])
                size = value if math.isfinite(value) and 0 <= value <= 500 else 0.0
            elif token in ("g", "rg", "k"):
                count = {"g": 1, "rg": 3, "k": 4}[token]
                if index >= count:
                    components = [float(item) for item in tokens[index - count:index]]
                    if all(0 <= item <= 1 for item in components):
                        color = _color(components)
        except ValueError:
            continue
    return size, color


class Box:
    """A widget's drawing area: upright width and height, the matrix that turns
    it by /MK /R, and the background and border it asks for."""

    def __init__(self, widget: DictionaryObject):
        x0, y0, x1, y1 = _numbers(get(widget, "/Rect"))
        width, height = abs(x1 - x0), abs(y1 - y0)
        mk = _dictionary(get(widget, "/MK"))
        rotation = int(get(mk, "/R", 0)) % 360
        if rotation in (90, 270):
            width, height = height, width
        self.width, self.height = width, height
        self.matrix = {
            90: (0, 1, -1, 0, 0, 0), 180: (-1, 0, 0, -1, 0, 0), 270: (0, -1, 1, 0, 0, 0),
        }.get(rotation, (1, 0, 0, 1, 0, 0))
        self.background = _color(_numbers(get(mk, "/BG")))
        self.border_color = _color(_numbers(get(mk, "/BC")), stroke=True)
        border_width = get(_dictionary(get(widget, "/BS")), "/W", 1)
        self.border = max(float(border_width), 0) if self.border_color else 0

    def decoration(self) -> list[str]:
        operators = []
        if self.background:
            operators.append(f"q {self.background} 0 0 {pdf_number(self.width)} {pdf_number(self.height)} re f Q")
        if self.border:
            half = self.border / 2
            operators.append(
                f"q {self.border_color} {pdf_number(self.border)} w {pdf_number(half)} {pdf_number(half)} "
                f"{pdf_number(self.width - self.border)} {pdf_number(self.height - self.border)} re S Q"
            )
        return operators


class AppearanceFactory:
    """Builds the form XObjects in one writer, sharing the font."""

    def __init__(self, writer: PdfWriter):
        self.writer = writer
        self._font = None

    def _xobject(self, box: Box, operators: list[str], text: bool):
        stream = DecodedStreamObject()
        stream.set_data("\n".join(operators).encode("ascii"))
        resources = DictionaryObject()
        if text:
            if self._font is None:
                self._font = self.writer._add_object(DictionaryObject({
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                    NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
                }))
            resources[NameObject("/Font")] = DictionaryObject({NameObject("/Helv"): self._font})
        stream.update({
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject(FloatObject(v) for v in (0, 0, box.width, box.height)),
            NameObject("/Matrix"): ArrayObject(FloatObject(v) for v in box.matrix),
            NameObject("/Resources"): resources,
        })
        return self.writer._add_object(stream)

    def _text_block(self, box: Box, runs: list[tuple[float, float, str]], size: float, color: str,
                    under: list[str] = ()):
        """A text field or list appearance; each run is (x, baseline, text)."""
        inset = max(box.border, 1)
        operators = box.decoration()
        operators += [
            "/Tx BMC",
            "q",
            f"{pdf_number(inset / 2)} {pdf_number(inset / 2)} "
            f"{pdf_number(max(box.width - inset, 0))} {pdf_number(max(box.height - inset, 0))} re W n",
            *under,
            "BT",
            f"/Helv {pdf_number(size)} Tf {color}",
        ]
        operators += [
            f"1 0 0 1 {pdf_number(x)} {pdf_number(y)} Tm <{text.encode('cp1252').hex()}> Tj"
            for x, y, text in runs if text
        ]
        operators += ["ET", "Q", "EMC"]
        return self._xobject(box, operators, text=True)

    def single_line(self, box: Box, text: str, size: float, color: str, quadding: int):
        pad = box.border + 1
        limit = min(size or AUTO_FONT_SIZE, (box.height - 2 * box.border) / TEXT_HEIGHT)
        unit = helvetica_width(text, 1)
        if unit:
            limit = min(limit, (box.width - 2 * pad) / unit)
        if text and limit < MIN_FONT_SIZE:
            raise DoesNotFit
        x = {1: (box.width - unit * limit) / 2, 2: box.width - pad - unit * limit}.get(quadding, pad)
        return self._text_block(box, [(x, _baseline(box, limit), text)], max(limit, 0), color)

    def comb(self, box: Box, text: str, size: float, color: str, cells: int):
        cell = box.width / cells
        limit = min(size or AUTO_FONT_SIZE, (box.height - 2 * box.border) / TEXT_HEIGHT)
        widest = max((helvetica_width(char, 1) for char in text), default=0)
        if widest:
            limit = min(limit, cell / widest)
        if text and limit < MIN_FONT_SIZE:
            raise DoesNotFit
        baseline = _baseline(box, limit)
        runs = [
            (cell * index + (cell - helvetica_width(char, limit)) / 2, baseline, char)
            for index, char in enumerate(text)
        ]
        return self._text_block(box, runs, max(limit, 0), color)

    def multiline(self, box: Box, text: str, size: float, color: str, quadding: int):
        pad = box.border + 2
        room = box.width - 2 * pad
        start = size or AUTO_FONT_SIZE
        height = box.height - 2 * box.border
        # The sizes tried are start, start - 0.5, ...: binary search for the
        # first that fits, skipping those where not even one line would.
        low = max(math.ceil((start - height / LINE_HEIGHT) * 2), 0)
        high = math.floor((start - MIN_FONT_SIZE) * 2)
        lines, current = None, MIN_FONT_SIZE
        while low <= high:
            middle = (low + high) // 2
            candidate = start - middle / 2
            wrapped = wrap(text, candidate, room)
            if wrapped is not None and len(wrapped) * candidate * LINE_HEIGHT <= height:
                lines, current, high = wrapped, candidate, middle - 1
            else:
                low = middle + 1
        if lines is None:
            if not text:
                return self._text_block(box, [], MIN_FONT_SIZE, color)
            raise DoesNotFit
        runs = []
        baseline = box.height - box.border - current
        for line in lines:
            width = helvetica_width(line, current)
            x = {1: (box.width - width) / 2, 2: box.width - pad - width}.get(quadding, pad)
            runs.append((x, baseline, line))
            baseline -= current * LINE_HEIGHT
        return self._text_block(box, runs, current, color)

    def listbox(self, box: Box, labels: list[str], selected: list[int], size: float, color: str):
        """Every selected option has to be visible; returns (xobject, top index)."""
        pad = box.border + 2
        current = min(size or AUTO_FONT_SIZE, AUTO_FONT_SIZE if not size else size)
        span = selected[-1] - selected[0] + 1 if selected else 1
        widest = max((helvetica_width(labels[index], 1) for index in selected), default=0)
        if widest:
            current = min(current, (box.width - 2 * pad) / widest)
        current = min(current, (box.height - 2 * box.border) / (span * LINE_HEIGHT))
        if current < MIN_FONT_SIZE:
            if selected:
                raise DoesNotFit
            current = MIN_FONT_SIZE
        line = current * LINE_HEIGHT
        visible = max(int((box.height - 2 * box.border) // line), 1)
        top = min(selected[0] if selected else 0, max(len(labels) - visible, 0))
        under, runs = [], []
        for row, index in enumerate(range(top, min(top + visible, len(labels)))):
            row_top = box.height - box.border - row * line
            if index in selected:
                under.append(f"q 0.6 0.75 0.85 rg 0 {pdf_number(row_top - line)} {pdf_number(box.width)} {pdf_number(line)} re f Q")
            runs.append((pad, row_top - current * 0.9, labels[index]))
        return self._text_block(box, runs, current, color, under), top

    def button(self, box: Box, checked: bool, radio: bool):
        """A check box or radio mark, for widgets that bring no appearance."""
        operators = box.decoration()
        width, height = box.width, box.height
        side = min(width, height)
        cx, cy = width / 2, height / 2
        if radio:
            operators.append(f"q 0 G {pdf_number(side / 16)} w {_circle(cx, cy, side * 0.45)} S Q")
            if checked:
                operators.append(f"q 0 g {_circle(cx, cy, side * 0.25)} f Q")
        else:
            operators.append(
                f"q 0 G {pdf_number(side / 16)} w {pdf_number(cx - side * 0.45)} {pdf_number(cy - side * 0.45)} "
                f"{pdf_number(side * 0.9)} {pdf_number(side * 0.9)} re S Q"
            )
            if checked:
                operators.append(
                    f"q 0 G {pdf_number(side / 8)} w {pdf_number(cx - side * 0.3)} {pdf_number(cy)} m "
                    f"{pdf_number(cx - side * 0.08)} {pdf_number(cy - side * 0.25)} l "
                    f"{pdf_number(cx + side * 0.3)} {pdf_number(cy + side * 0.28)} l S Q"
                )
        return self._xobject(box, operators, text=False)


def _baseline(box: Box, size: float) -> float:
    """Centre the capitals, without letting descenders fall out."""
    return max((box.height - size * HELVETICA_CAP_HEIGHT) / 2, box.border + size * HELVETICA_DESCENDER)


def _circle(x: float, y: float, radius: float) -> str:
    k = radius * 0.5523
    points = [
        (x + radius, y + k, x + k, y + radius, x, y + radius),
        (x - k, y + radius, x - radius, y + k, x - radius, y),
        (x - radius, y - k, x - k, y - radius, x, y - radius),
        (x + k, y - radius, x + radius, y - k, x + radius, y),
    ]
    curves = " ".join(" ".join(map(pdf_number, curve)) + " c" for curve in points)
    return f"{pdf_number(x + radius)} {pdf_number(y)} m {curves}"


def wrap(text: str, size: float, room: float) -> list[str] | None:
    """Greedy word wrap; long words are split. None if not even one character fits."""
    lines = []
    space = helvetica_width(" ", size)
    for paragraph in text.split("\n"):
        line, used = "", 0.0
        for index, word in enumerate(paragraph.split(" ")):
            width = helvetica_width(word, size)
            if index and used + space + width <= room:
                line, used = f"{line} {word}", used + space + width
                continue
            if index:
                lines.append(line)
            line, used = "", 0.0
            for char in word:
                char_width = helvetica_width(char, size)
                if char_width > room:
                    return None
                if used + char_width > room:
                    lines.append(line)
                    line, used = "", 0.0
                line, used = line + char, used + char_width
        lines.append(line)
    return lines


class ContentScan:
    """How page content leaves the q/Q stack, reading each stream only once
    however many pages share it, within the limits above."""

    def __init__(self, writer: PdfWriter):
        self.writer = writer
        self.streams: dict[tuple, tuple[int, int]] = {}
        self.bytes = 0
        self.parts = 0
        self.added = 0

    def balance(self, items: list) -> tuple[int, int]:
        """(Q operators without a q, q operators left open) of the streams in a row."""
        self.parts += len(items)
        if self.parts > MAX_FLATTEN_CONTENT_PARTS:
            raise PageContentTooLarge
        missing = depth = 0
        for item in items:
            stream = item.get_object()
            if not isinstance(stream, StreamObject):
                continue
            pops, pushes = self._stream_balance(stream)
            missing += max(pops - depth, 0)
            depth = max(depth - pops, 0) + pushes
        self.added += missing + depth
        if self.added > MAX_FLATTEN_BALANCE_OPERATORS:
            raise PageContentTooLarge
        return missing, depth

    def _stream_balance(self, stream: StreamObject) -> tuple[int, int]:
        # Keyed by the stored bytes, not the object: cloning a PDF copies a stream
        # once for each /Contents array that holds it.
        if isinstance(stream, EncodedStreamObject):
            key = (stream._data, str(stream.get("/Filter")), str(stream.get("/DecodeParms")))
        else:
            key = (stream.get_data(), None, None)
        result = self.streams.get(key)
        if result is None:
            cancellation.raise_if_cancelled()
            data = stream_data(stream)
            self.bytes += len(data)
            if self.bytes > MAX_FLATTEN_CONTENT_BYTES:
                raise PageContentTooLarge
            content = ContentStream(None, self.writer)
            content.set_data(data)
            missing = depth = 0
            for _, operator in content.operations:
                if operator == b"q":
                    depth += 1
                elif operator == b"Q":
                    if depth:
                        depth -= 1
                    else:
                        missing += 1
            result = self.streams[key] = (missing, depth)
        return result


def flatten_page(writer: PdfWriter, page: PageObject, scan: ContentScan, default_font_resources=None) -> None:
    """Draw the visible widgets of a page into its content and remove them."""
    annotations = get(page, "/Annots")
    if annotations is None:
        return
    kept, drawings = ArrayObject(), []
    for reference in annotations:
        annotation = reference.get_object()
        if not isinstance(annotation, DictionaryObject) or get(annotation, "/Subtype") != "/Widget":
            kept.append(reference)
            continue
        drawing = _placement(writer, annotation, default_font_resources)
        if drawing:
            drawings.append(drawing)
    if drawings:
        _draw_on_page(writer, page, drawings, scan)
    if kept:
        page[NameObject("/Annots")] = kept
    else:
        del page[NameObject("/Annots")]


def _placement(writer: PdfWriter, widget: DictionaryObject, default_font_resources):
    """(XObject reference, cm operands) that puts a widget's appearance where a
    viewer would show it (PDF 32000, 12.5.5), or None if it shows nothing."""
    if int(get(widget, "/F", 0)) & HIDDEN_FLAGS:
        return None
    normal = get(_dictionary(get(widget, "/AP")), "/N")
    if normal is None:
        return None
    if not isinstance(normal, StreamObject):
        state = get(widget, "/AS")
        normal = get(normal, state) if state is not None else None
    if not isinstance(normal, StreamObject) or normal.indirect_reference is None:
        return None
    normal[NameObject("/Type")] = NameObject("/XObject")
    normal[NameObject("/Subtype")] = NameObject("/Form")
    if "/Resources" not in normal and default_font_resources is not None:
        normal[NameObject("/Resources")] = default_font_resources
    bbox = _numbers(get(normal, "/BBox"))
    rect = _numbers(get(widget, "/Rect"))
    if len(bbox) != 4 or len(rect) != 4:
        return None
    a, b, c, d, e, f = _numbers(get(normal, "/Matrix")) or (1, 0, 0, 1, 0, 0)
    corners = [(x, y) for x in (bbox[0], bbox[2]) for y in (bbox[1], bbox[3])]
    xs = [a * x + c * y + e for x, y in corners]
    ys = [b * x + d * y + f for x, y in corners]
    left, right = sorted((rect[0], rect[2]))
    bottom, top = sorted((rect[1], rect[3]))
    if max(xs) - min(xs) <= 0 or max(ys) - min(ys) <= 0 or right == left or top == bottom:
        return None
    sx = (right - left) / (max(xs) - min(xs))
    sy = (top - bottom) / (max(ys) - min(ys))
    matrix = (sx, 0, 0, sy, left - min(xs) * sx, bottom - min(ys) * sy)
    return normal.indirect_reference, " ".join(f"{value:.6f}" for value in matrix)


def _stream(writer: PdfWriter, data: str):
    stream = DecodedStreamObject()
    stream.set_data(data.encode("ascii"))
    return writer._add_object(stream)


def _inherited(page: DictionaryObject, key: str):
    node, seen = page, 0
    while node is not None and seen < 64:
        if key in node:
            return node[key]
        parent = node.get("/Parent")
        node, seen = parent.get_object() if parent is not None else None, seen + 1
    return None


def _draw_on_page(writer: PdfWriter, page: PageObject, drawings: list, scan: ContentScan) -> None:
    # Resources may be shared by several pages, so this page gets its own copy.
    resources = DictionaryObject(_dictionary(_inherited(page, "/Resources")))
    xobjects = DictionaryObject(_dictionary(get(resources, "/XObject")))
    names: dict[int, str] = {}
    operators, number = [], 0
    for reference, matrix in drawings:
        if reference.idnum not in names:
            number += 1
            while f"/Campo{number}" in xobjects:
                number += 1
            names[reference.idnum] = f"/Campo{number}"
            xobjects[NameObject(f"/Campo{number}")] = reference
        operators.append(f"q {matrix} cm {names[reference.idnum]} Do Q")
    resources[NameObject("/XObject")] = xobjects
    page[NameObject("/Resources")] = resources

    # The page's own content is wrapped in q ... Q so whatever state it leaves
    # behind does not move or clip the fields. It is not rewritten.
    # A Q without its q would pop that wrapper, so one more q is added for each.
    items = []
    if "/Contents" in page:
        raw = page.raw_get("/Contents")
        resolved = raw.get_object()
        if isinstance(resolved, ArrayObject):
            items = resolved
        elif isinstance(resolved, StreamObject):
            items = [raw]
    missing, unclosed = scan.balance(items)
    head = "q\n" * (missing + 1)
    tail = "\n" + "Q\n" * (unclosed + 1) + "\n".join(operators) + "\n"
    page[NameObject("/Contents")] = ArrayObject([_stream(writer, head), *items, _stream(writer, tail)])
