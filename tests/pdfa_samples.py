"""Inputs for the veraPDF checks: the things PDF/A cares most about."""
from io import BytesIO
import zlib

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, FloatObject, NameObject, NumberObject, StreamObject

from conftest import make_pdf, sideways_text_pdf


def transparency_pdf() -> bytes:
    """Half-transparent rectangles, a blend mode and an image with a soft mask."""
    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)

    def image(data: bytes, colorspace: str, **extra) -> object:
        stream = StreamObject()
        stream._data = zlib.compress(data)
        stream.update({
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(2),
            NameObject("/Height"): NumberObject(2),
            NameObject("/BitsPerComponent"): NumberObject(8),
            NameObject("/ColorSpace"): NameObject(colorspace),
            NameObject("/Filter"): NameObject("/FlateDecode"),
        })
        stream.update({NameObject(f"/{key}"): value for key, value in extra.items()})
        return writer._add_object(stream)

    mask = image(bytes([0, 85, 170, 255]), "/DeviceGray")
    picture = image(bytes([200, 30, 30] * 4), "/DeviceRGB", SMask=mask)
    state = DictionaryObject({
        NameObject("/Type"): NameObject("/ExtGState"),
        NameObject("/ca"): FloatObject(0.5),
        NameObject("/CA"): FloatObject(0.5),
        NameObject("/BM"): NameObject("/Multiply"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/ExtGState"): DictionaryObject({NameObject("/Half"): writer._add_object(state)}),
        NameObject("/XObject"): DictionaryObject({NameObject("/Soft"): picture}),
    })
    content = DecodedStreamObject()
    content.set_data(
        b"q /Half gs 1 0 0 rg 20 20 100 100 re f 0 0 1 rg 70 70 100 100 re f Q q 60 0 0 60 120 10 cm /Soft Do Q"
    )
    page[NameObject("/Contents")] = writer._add_object(content)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


SAMPLES = {
    # Text in Helvetica that the input does not embed.
    "text": sideways_text_pdf,
    "image": lambda: make_pdf(2),
    "transparency": transparency_pdf,
}
