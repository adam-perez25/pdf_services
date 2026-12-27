import base64
from contextlib import contextmanager
import errno
from io import BytesIO
import zipfile
import zlib

from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    BooleanObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NumberObject,
    StreamObject,
)
import pytest

from app import cancellation, heavy_jobs
import app.config as config
import app.errors as errors
import app.routers.extract_images as images_router
from conftest import make_pdf


def jpeg_bytes(color: str = "red", size=(40, 30)) -> bytes:
    output = BytesIO()
    Image.new("RGB", size, color).save(output, format="JPEG")
    return output.getvalue()


def add_image(writer, data: bytes, width: int, height: int, filter_name: str, color_space="/DeviceRGB",
              bits: int = 8, smask=None):
    """Add an image XObject whose stream holds `data` exactly as given."""
    image = StreamObject()
    image._data = data
    image.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(width),
        NameObject("/Height"): NumberObject(height),
        NameObject("/ColorSpace"): NameObject(color_space),
        NameObject("/BitsPerComponent"): NumberObject(bits),
        NameObject("/Filter"): NameObject(filter_name),
    })
    if smask is not None:
        image[NameObject("/SMask")] = smask
    return writer._add_object(image)


def add_jpeg(writer, data: bytes, width: int = 40, height: int = 30, smask=None):
    return add_image(writer, data, width, height, "/DCTDecode", smask=smask)


def add_flate(writer, color=(10, 200, 30), size=(8, 6), smask=None):
    raw = bytes(color) * (size[0] * size[1])
    return add_image(writer, zlib.compress(raw), *size, "/FlateDecode", smask=smask)


def add_mask(writer, value: int, size):
    return add_image(writer, zlib.compress(bytes([value]) * (size[0] * size[1])), *size, "/FlateDecode",
                     color_space="/DeviceGray")


def add_page(writer, *references):
    page = writer.add_blank_page(200, 200)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/XObject"): DictionaryObject(
            {NameObject(f"/Im{n}"): reference for n, reference in enumerate(references)}
        ),
    })
    return page


def pdf_bytes(writer: PdfWriter) -> bytes:
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def jpeg_pdf(*colors: str) -> bytes:
    """One page per colour, each with its own JPEG."""
    writer = PdfWriter()
    for color in colors:
        add_page(writer, add_jpeg(writer, jpeg_bytes(color)))
    return pdf_bytes(writer)


def extract(client, content: bytes, filename: str = "informe.pdf", headers=None, **data):
    return client.post(
        "/api/extract-images", files={"file": (filename, content, "application/pdf")}, data=data, headers=headers
    )


def zip_entries(response) -> dict[str, bytes]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(BytesIO(response.content)) as archive:
        assert all(info.compress_type == zipfile.ZIP_STORED for info in archive.infolist())
        return {name: archive.read(name) for name in archive.namelist()}


def test_a_single_jpeg_comes_back_byte_for_byte(client, documents_dir):
    original = jpeg_bytes()
    writer = PdfWriter()
    add_page(writer, add_jpeg(writer, original))

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["content-disposition"] == 'attachment; filename="informe-page-001-img-1.jpg"'
    assert response.headers["x-image-count"] == "1"
    assert response.headers["x-skipped-count"] == "0"
    assert response.content == original
    assert list(documents_dir.iterdir()) == []


def test_several_images_come_back_in_a_zip_named_by_page(client, documents_dir):
    original = jpeg_bytes()
    writer = PdfWriter()
    add_page(writer, add_jpeg(writer, original), add_flate(writer))
    add_page(writer)
    add_page(writer, add_flate(writer, color=(0, 0, 255), size=(5, 7)))

    response = extract(client, pdf_bytes(writer), base_name="fotos")

    entries = zip_entries(response)
    assert list(entries) == ["fotos-page-001-img-1.jpg", "fotos-page-001-img-2.png", "fotos-page-003-img-1.png"]
    assert response.headers["content-disposition"] == 'attachment; filename="fotos-images.zip"'
    assert response.headers["x-image-count"] == "3"
    assert entries["fotos-page-001-img-1.jpg"] == original
    png = Image.open(BytesIO(entries["fotos-page-001-img-2.png"]))
    assert (png.size, png.convert("RGB").getpixel((0, 0))) == ((8, 6), (10, 200, 30))
    assert list(documents_dir.iterdir()) == []


def test_the_original_size_is_kept_whatever_the_page_shows(client):
    writer = PdfWriter()
    add_page(writer, add_jpeg(writer, jpeg_bytes(size=(1200, 900)), 1200, 900))

    response = extract(client, pdf_bytes(writer))

    assert Image.open(BytesIO(response.content)).size == (1200, 900)


def test_an_image_shared_by_pages_is_extracted_once(client):
    writer = PdfWriter()
    logo = add_jpeg(writer, jpeg_bytes("blue"))
    for _ in range(5):
        add_page(writer, logo)
    # The same picture stored again as another object is also a duplicate.
    add_page(writer, add_jpeg(writer, jpeg_bytes("blue")))

    response = extract(client, pdf_bytes(writer))

    assert response.headers["x-image-count"] == "1"
    assert response.headers["content-type"] == "image/jpeg"


def add_form(writer, resources: DictionaryObject):
    form = DecodedStreamObject()
    form.set_data(b"")
    form.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Form"),
        NameObject("/BBox"): ArrayObject(NumberObject(value) for value in (0, 0, 100, 100)),
        NameObject("/Resources"): resources,
    })
    return writer._add_object(form)


def test_images_inside_forms_are_found_and_a_form_cycle_ends(client):
    writer = PdfWriter()
    inner = DictionaryObject()
    resources = DictionaryObject({NameObject("/XObject"): inner})
    form = add_form(writer, resources)
    inner[NameObject("/Me")] = form  # the form contains itself
    inner[NameObject("/Im0")] = add_jpeg(writer, jpeg_bytes())
    add_page(writer, form)

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 200
    assert response.headers["x-image-count"] == "1"


@pytest.mark.parametrize("base", ["flate", "jpeg"])
def test_a_soft_mask_becomes_transparency_in_a_png(client, base):
    writer = PdfWriter()
    mask = add_mask(writer, 128, (40, 30))
    if base == "flate":
        image = add_flate(writer, size=(40, 30), smask=mask)
    else:
        image = add_jpeg(writer, jpeg_bytes(), smask=mask)
    add_page(writer, image)

    response = extract(client, pdf_bytes(writer))

    # Only the picture: the mask is not a second image.
    assert response.headers["x-image-count"] == "1"
    assert response.headers["content-type"] == "image/png"
    png = Image.open(BytesIO(response.content))
    assert png.mode == "RGBA"
    assert png.getpixel((0, 0))[3] == 128


def test_a_pdf_without_images_is_explained(client, documents_dir):
    writer = PdfWriter()
    writer.add_blank_page(200, 200)

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 400
    assert response.json()["detail"] == images_router.NO_IMAGES_MESSAGE
    assert list(documents_dir.iterdir()) == []


def test_only_pdf_files_are_accepted(client):
    assert extract(client, b"hola", filename="nota.txt").status_code == 400
    broken = extract(client, b"esto no es un PDF")
    assert broken.status_code == 400
    assert broken.json()["detail"] == "No se pudieron extraer las imágenes del PDF."


def encrypted(content: bytes, user_password: str, owner_password: str) -> bytes:
    writer = PdfWriter(clone_from=BytesIO(content))
    writer.encrypt(user_password=user_password, owner_password=owner_password, algorithm="AES-256")
    return pdf_bytes(writer)


def test_password_protected_pdfs_are_rejected(client):
    response = extract(client, encrypted(jpeg_pdf("red"), "secreto", "secreto"))

    assert response.status_code == 400
    assert response.json()["detail"] == errors.ENCRYPTED_PDF_MESSAGE


def test_owner_only_passwords_still_open(client):
    response = extract(client, encrypted(jpeg_pdf("red"), "", "dueño"))

    assert response.status_code == 200
    assert response.headers["x-image-count"] == "1"


def test_an_image_over_the_pixel_cap_is_skipped_before_decoding(client, monkeypatch):
    writer = PdfWriter()
    huge = add_image(writer, zlib.compress(b"\x00" * 100), 20000, 20000, "/FlateDecode")
    add_page(writer, huge, add_jpeg(writer, jpeg_bytes()))

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 200
    assert response.headers["x-image-count"] == "1"
    assert response.headers["x-skipped-count"] == "1"


def test_a_soft_mask_over_the_pixel_cap_skips_its_image(client):
    writer = PdfWriter()
    mask = add_image(writer, zlib.compress(b"\x00"), 20000, 20000, "/FlateDecode", color_space="/DeviceGray")
    add_page(writer, add_flate(writer, smask=mask), add_jpeg(writer, jpeg_bytes()))

    response = extract(client, pdf_bytes(writer))

    assert (response.headers["x-image-count"], response.headers["x-skipped-count"]) == ("1", "1")


def test_a_decompression_bomb_is_skipped(client, documents_dir):
    # A small stream that inflates past pypdf's 75 MB output limit.
    bomb = zlib.compress(b"\x00" * 90_000_000, 9)
    writer = PdfWriter()
    add_page(writer, add_image(writer, bomb, 100, 100, "/FlateDecode"))

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 400
    assert response.json()["detail"] == images_router.ALL_SKIPPED_MESSAGE
    assert list(documents_dir.iterdir()) == []


def test_fake_jpeg_data_is_not_handed_out_as_a_jpeg(client):
    writer = PdfWriter()
    add_page(writer, add_jpeg(writer, b"<script>alert(1)</script>"))

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 400
    assert response.json()["detail"] == images_router.ALL_SKIPPED_MESSAGE


@pytest.mark.parametrize("setting, value, status, fragment", [
    ("EXTRACT_IMAGES_MAX_IMAGES", 2, 400, "más de 2 imágenes"),
    ("EXTRACT_IMAGES_MAX_MB", 0, 400, "máximo de 0 MB"),
    ("EXTRACT_IMAGES_MIN_FREE_MB", 10**12, 507, "disco temporal"),
])
def test_output_limits(client, documents_dir, monkeypatch, setting, value, status, fragment):
    monkeypatch.setattr(config, setting, value)

    response = extract(client, jpeg_pdf("red", "green", "blue"))

    assert response.status_code == status
    assert fragment in response.json()["detail"]
    assert list(documents_dir.iterdir()) == []


def test_the_size_limit_also_covers_a_single_image(client, monkeypatch):
    monkeypatch.setattr(config, "EXTRACT_IMAGES_MAX_MB", 0)

    assert extract(client, jpeg_pdf("red")).status_code == 400


def test_a_full_disk_answers_507(client, documents_dir, monkeypatch):
    def full_disk(self, *args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(zipfile.ZipFile, "writestr", full_disk)

    response = extract(client, jpeg_pdf("red", "green"))

    assert response.status_code == 507
    assert response.json()["detail"] == images_router.DISK_FULL_MESSAGE
    assert list(documents_dir.iterdir()) == []


def test_a_job_over_its_time_limit_answers_504(client, documents_dir, monkeypatch):
    monkeypatch.setattr(config, "EXTRACT_IMAGES_TIMEOUT_SECONDS", -1)

    response = extract(client, jpeg_pdf("red", "green"))

    assert response.status_code == 504
    assert list(documents_dir.iterdir()) == []


def test_a_cancelled_extraction_answers_499_and_leaves_nothing(client, documents_dir, monkeypatch):
    real = images_router.image_bytes
    done = []

    def cancel_after_two(image):
        done.append(image)
        if len(done) == 2:
            # As if the Cancelar button had been pressed meanwhile.
            assert cancellation.cancel_job("b" * 32)
        return real(image)

    monkeypatch.setattr(images_router, "image_bytes", cancel_after_two)

    response = extract(
        client, jpeg_pdf("red", "green", "blue", "black"), headers={cancellation.JOB_ID_HEADER: "b" * 32}
    )

    assert response.status_code == 499
    assert response.json()["detail"] == cancellation.CANCELLED_MESSAGE
    assert len(done) == 2
    assert list(documents_dir.iterdir()) == []


@pytest.fixture
def reservations(monkeypatch):
    asked = []

    @contextmanager
    def recording(megabytes, uploads=()):
        asked.append(megabytes)
        yield

    monkeypatch.setattr(heavy_jobs, "heavy_job", recording)
    return asked


def test_a_small_file_with_a_big_image_reserves_memory_for_its_pixels(client, reservations):
    writer = PdfWriter()
    add_page(writer, add_image(writer, zlib.compress(b"\x00" * 100), 8000, 5000, "/FlateDecode"))

    extract(client, pdf_bytes(writer))

    assert reservations == [0, heavy_jobs.decoded_image_mb(80_000_000)]  # big: reserved twice


def test_a_passed_through_jpeg_reserves_nothing(client, reservations):
    extract(client, jpeg_pdf("red"))

    assert reservations == [0, 0]


def test_a_busy_server_answers_503(client, documents_dir, monkeypatch):
    limiter = heavy_jobs.HeavyJobLimiter()
    assert limiter.acquire(1000, 1000, 5)
    monkeypatch.setattr(heavy_jobs, "HEAVY_JOBS", limiter)
    monkeypatch.setattr(config, "HEAVY_JOB_BUDGET_MB", 1000)
    monkeypatch.setattr(config, "HEAVY_JOB_WAIT_SECONDS", 1)
    writer = PdfWriter()
    add_page(writer, add_image(writer, zlib.compress(b"\x00" * 100), 8000, 5000, "/FlateDecode"))

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 503
    assert response.headers["retry-after"]
    assert list(documents_dir.iterdir()) == []


def test_pages_built_from_pictures_give_one_image_each(client):
    # make_pdf builds its pages from pictures: a real-world shape of input.
    response = extract(client, make_pdf(3))

    assert response.status_code == 200
    assert response.headers["x-image-count"] == "3"


def test_the_page_is_served_and_posts_to_the_api(client):
    html = client.get("/extract-images").text
    assert "/static/extract-images.js" in html
    script = client.get("/static/extract-images.js")
    assert script.status_code == 200
    assert 'postForm("/api/extract-images"' in script.text


def indexed_image(writer, size=(4, 4)):
    lookup = DecodedStreamObject()
    lookup.set_data(bytes((200, 10, 10, 10, 10, 200)))
    lookup = writer._add_object(lookup.flate_encode())
    image = add_image(writer, zlib.compress(bytes([1]) * (size[0] * size[1])), *size, "/FlateDecode")
    image.get_object()[NameObject("/ColorSpace")] = ArrayObject(
        [NameObject("/Indexed"), NameObject("/DeviceRGB"), NumberObject(1), lookup]
    )
    return image


@pytest.mark.parametrize("kind, extension, mode, pixel", [
    ("indexed", "png", "RGB", (10, 10, 200)),
    ("one-bit", "png", "1", 255),
    ("cmyk", "tif", "CMYK", (0, 255, 0, 0)),
])
def test_other_encodings_are_rebuilt(client, kind, extension, mode, pixel):
    writer = PdfWriter()
    if kind == "indexed":
        image = indexed_image(writer)
    elif kind == "one-bit":
        image = add_image(writer, zlib.compress(b"\xff" * 4), 8, 4, "/FlateDecode",
                          color_space="/DeviceGray", bits=1)
    else:
        image = add_image(writer, zlib.compress(bytes((0, 255, 0, 0)) * 16), 4, 4, "/FlateDecode",
                          color_space="/DeviceCMYK")
    add_page(writer, image)

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 200, response.text
    assert response.headers["content-disposition"].endswith(f'-img-1.{extension}"')
    picture = Image.open(BytesIO(response.content))
    assert (picture.mode, picture.getpixel((0, 0))) == (mode, pixel)


def test_nothing_decompressed_stays_cached_after_an_image(client, monkeypatch):
    # pypdf caches what it inflates, the palette included: with thousands of
    # images, big palettes would add up to many GB.
    writer = PdfWriter()
    add_page(writer, indexed_image(writer), add_mask(writer, 1, (3, 3)))
    add_page(writer, add_flate(writer, smask=add_mask(writer, 9, (8, 6))))
    seen = []
    real = images_router.find_images

    def spy(reader):
        found = real(reader)
        seen.append((reader, found))
        return found

    monkeypatch.setattr(images_router, "find_images", spy)

    assert extract(client, pdf_bytes(writer)).status_code == 200

    reader, _ = seen[0]
    cached = [
        obj for obj in reader.resolved_objects.values()
        if isinstance(obj, StreamObject) and getattr(obj, "decoded_self", None) is not None
    ]
    assert cached == []


@pytest.mark.parametrize("key", ["/Junk", "/ColorSpace"])
def test_releasing_an_image_does_not_multiply_repeated_references(monkeypatch, key):
    # Arrays repeating one reference N times at each level used to cost N^3.
    writer = PdfWriter()
    inner = writer._add_object(ArrayObject([writer._add_object(NumberObject(1))] * 40))
    middle = writer._add_object(ArrayObject([inner] * 40))
    image = add_flate(writer).get_object()
    image[NameObject(key)] = ArrayObject([middle] * 40)
    calls = []
    real = IndirectObject.get_object

    def counting(self):
        calls.append(self)
        return real(self)

    monkeypatch.setattr(IndirectObject, "get_object", counting)

    images_router.release_decoded(image)

    assert len(calls) < 200


def test_a_soft_mask_of_another_size_is_resized_to_the_image(client):
    writer = PdfWriter()
    add_page(writer, add_flate(writer, size=(40, 30), smask=add_mask(writer, 128, (10, 6))))

    response = extract(client, pdf_bytes(writer))

    png = Image.open(BytesIO(response.content))
    assert (png.mode, png.size, png.getpixel((39, 29))) == ("RGBA", (40, 30), (10, 200, 30, 128))


def add_stencil(writer, rows: bytes, size, decode=None):
    """A 1 bit explicit mask: sample 0 paints the image, 1 leaves it out."""
    mask = add_image(writer, zlib.compress(rows), *size, "/FlateDecode", bits=1)
    stencil = mask.get_object()
    del stencil["/ColorSpace"]
    del stencil["/BitsPerComponent"]
    stencil[NameObject("/ImageMask")] = BooleanObject(True)
    if decode is not None:
        stencil[NameObject("/Decode")] = ArrayObject(NumberObject(value) for value in decode)
    return mask


@pytest.mark.parametrize("base, decode, alphas", [
    ("flate", None, (255, 0)),
    ("flate", (1, 0), (0, 255)),
    ("jpeg", None, (255, 0)),
])
def test_a_stencil_mask_becomes_transparency(client, base, decode, alphas):
    writer = PdfWriter()
    image = add_flate(writer, size=(8, 2)) if base == "flate" else add_jpeg(writer, jpeg_bytes(size=(8, 2)), 8, 2)
    # Top row 00000000, bottom row 11111111.
    image.get_object()[NameObject("/Mask")] = add_stencil(writer, b"\x00\xff", (8, 2), decode)
    add_page(writer, image)

    response = extract(client, pdf_bytes(writer))

    assert response.headers["x-image-count"] == "1"
    png = Image.open(BytesIO(response.content))
    assert png.mode == "RGBA"
    assert (png.getpixel((0, 0))[3], png.getpixel((0, 1))[3]) == alphas


@pytest.mark.parametrize("color_space, raw, key", [
    ("/DeviceRGB", bytes((10, 200, 30, 10, 200, 99)), (0, 20, 190, 210, 20, 40)),
    ("/DeviceGray", bytes((5, 200)), (0, 9)),
])
def test_a_colour_key_mask_becomes_transparency(client, color_space, raw, key):
    writer = PdfWriter()
    image = add_image(writer, zlib.compress(raw), 2, 1, "/FlateDecode", color_space=color_space)
    image.get_object()[NameObject("/Mask")] = ArrayObject(NumberObject(value) for value in key)
    add_page(writer, image)

    response = extract(client, pdf_bytes(writer))

    png = Image.open(BytesIO(response.content)).convert("RGBA")
    assert (png.getpixel((0, 0))[3], png.getpixel((1, 0))[3]) == (0, 255)


# A number longer than pypdf reads, so the object cannot even be loaded. pypdf
# cannot write it: it replaces a name of the same length, so the offsets hold.
INFINITE = b"1" + b"0" * 399 + b".0"


@pytest.mark.parametrize("key, value", [
    ("/Filter", ArrayObject([ArrayObject([NameObject("/FlateDecode")])])),
    ("/Width", NameObject("/" + "x" * (len(INFINITE) - 1))),
], ids=["filter", "unreadable"])
def test_a_malformed_image_dictionary_only_skips_that_image(client, key, value):
    writer = PdfWriter()
    bad = add_flate(writer)
    bad.get_object()[NameObject(key)] = value
    add_page(writer, bad, add_jpeg(writer, jpeg_bytes()))
    content = pdf_bytes(writer).replace(b"/" + b"x" * (len(INFINITE) - 1), INFINITE)

    response = extract(client, content)

    assert response.status_code == 200, response.text
    assert (response.headers["x-image-count"], response.headers["x-skipped-count"]) == ("1", "1")


def test_an_infinite_size_counts_as_no_size():
    image = DictionaryObject({
        NameObject("/Width"): FloatObject("1" + "0" * 400),
        NameObject("/Height"): NumberObject(1),
    })

    assert images_router.declared_pixels(image) == 0


@pytest.mark.parametrize("image_format, filter_name", [("JPEG", "/DCTDecode"), ("JPEG2000", "/JPXDecode")])
def test_memory_is_reserved_for_the_real_size_of_a_rebuilt_jpeg(client, reservations, image_format, filter_name):
    output = BytesIO()
    Image.new("RGB", (4000, 3000), "red").save(output, format=image_format)
    writer = PdfWriter()
    mask = add_mask(writer, 128, (10, 10))
    add_page(writer, add_image(writer, output.getvalue(), 10, 10, filter_name, smask=mask))

    extract(client, pdf_bytes(writer))

    assert reservations == [0, heavy_jobs.decoded_image_mb(12_000_000)]


def test_a_shared_wrapped_jpeg_mask_is_read_once(client, monkeypatch):
    # The mask is a JPEG inside a Flate stream: reading its real size inflates it.
    output = BytesIO()
    Image.new("L", (40, 30), 128).save(output, format="JPEG")
    writer = PdfWriter()
    mask = add_image(writer, zlib.compress(output.getvalue()), 40, 30, "/FlateDecode", color_space="/DeviceGray")
    mask.get_object()[NameObject("/Filter")] = ArrayObject([NameObject("/FlateDecode"), NameObject("/DCTDecode")])
    add_page(writer, *(add_flate(writer, color=(n, 0, 0), size=(40, 30), smask=mask) for n in range(5)))
    headers_read = []
    real = Image.open

    def counting(*args, **kwargs):
        if kwargs.get("formats") == ("JPEG", "JPEG2000"):
            headers_read.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(images_router.Image, "open", counting)

    response = extract(client, pdf_bytes(writer))

    assert response.headers["x-image-count"] == "5"
    assert len(headers_read) == 1


class FakeClock:
    now = 0.0

    def monotonic(self):
        return self.now


def test_the_time_limit_also_covers_the_size_pass(client, documents_dir, monkeypatch):
    clock = FakeClock()
    looked_at = []

    def slow(image):
        looked_at.append(image)
        clock.now += 10_000
        return 0

    monkeypatch.setattr(images_router, "time", clock)
    monkeypatch.setattr(images_router, "reservation_pixels", slow)

    response = extract(client, jpeg_pdf("red", "green", "blue"))

    assert response.status_code == 504
    assert len(looked_at) == 1
    assert list(documents_dir.iterdir()) == []


def test_the_size_pass_can_be_cancelled(client, documents_dir, monkeypatch):
    looked_at = []

    def cancel(image):
        looked_at.append(image)
        assert cancellation.cancel_job("c" * 32)
        return 0

    monkeypatch.setattr(images_router, "reservation_pixels", cancel)

    response = extract(client, jpeg_pdf("red", "green", "blue"), headers={cancellation.JOB_ID_HEADER: "c" * 32})

    assert response.status_code == 499
    assert len(looked_at) == 1
    assert list(documents_dir.iterdir()) == []


def test_waiting_for_memory_does_not_count_towards_the_time_limit(client, monkeypatch):
    clock = FakeClock()

    @contextmanager
    def queued(megabytes, uploads=()):
        clock.now += 10_000
        yield

    monkeypatch.setattr(images_router, "time", clock)
    monkeypatch.setattr(heavy_jobs, "heavy_job", queued)

    assert extract(client, jpeg_pdf("red", "green")).status_code == 200


def test_a_larger_soft_mask_keeps_its_detail(client):
    # Scanned pages (MRC): a small colour layer under a detailed mask.
    alpha = bytes(255 if x % 2 else 0 for x in range(40)) * 30
    writer = PdfWriter()
    mask = add_image(writer, zlib.compress(alpha), 40, 30, "/FlateDecode", color_space="/DeviceGray")
    add_page(writer, add_flate(writer, size=(10, 6), smask=mask))

    response = extract(client, pdf_bytes(writer))

    png = Image.open(BytesIO(response.content))
    assert (png.mode, png.size) == ("RGBA", (40, 30))
    assert png.getchannel("A").tobytes() == alpha
    assert png.getpixel((39, 29)) == (10, 200, 30, 255)


def test_a_larger_stencil_mask_keeps_its_detail(client):
    writer = PdfWriter()
    image = add_flate(writer, size=(4, 1))
    image.get_object()[NameObject("/Mask")] = add_stencil(writer, b"\x00\xff", (8, 2))
    add_page(writer, image)

    response = extract(client, pdf_bytes(writer))

    png = Image.open(BytesIO(response.content))
    assert png.size == (8, 2)
    assert (png.getpixel((0, 0))[3], png.getpixel((0, 1))[3]) == (255, 0)


def test_a_mask_larger_on_one_side_only_is_resized_to_the_image(client):
    # Taking the larger of each side could go past the pixel cap.
    writer = PdfWriter()
    add_page(writer, add_flate(writer, size=(40, 30), smask=add_mask(writer, 128, (80, 10))))

    response = extract(client, pdf_bytes(writer))

    assert Image.open(BytesIO(response.content)).size == (40, 30)


def test_a_large_scan_over_the_library_default_limit_is_extracted(client):
    """6000 x 4500 RGB inflates to 81 MB, past the 75 MB pypdf stops at."""
    writer = PdfWriter()
    add_page(writer, add_flate(writer, size=(6000, 4500)))

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 200, response.text
    with Image.open(BytesIO(response.content)) as picture:
        assert picture.size == (6000, 4500)
        assert picture.getpixel((5999, 4499)) == (10, 200, 30)


def test_a_stream_far_larger_than_its_image_is_still_stopped(client):
    writer = PdfWriter()
    bomb = zlib.compress(bytes(90_000_000), 1)
    add_page(writer, add_image(writer, bomb, 8, 6, "/FlateDecode"))

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 400
    assert response.json()["detail"] == images_router.ALL_SKIPPED_MESSAGE


@pytest.mark.parametrize("filter_name, encode", [
    ("/ASCIIHexDecode", lambda data: data.hex().encode() + b">"),
    ("/ASCII85Decode", lambda data: base64.a85encode(data) + b"~>"),
])
def test_an_indexed_image_keeps_its_palette(client, filter_name, encode):
    writer = PdfWriter()
    reference = add_image(writer, encode(bytes([1] * 48)), 8, 6, filter_name)
    reference.get_object()[NameObject("/ColorSpace")] = ArrayObject([
        NameObject("/Indexed"), NameObject("/DeviceRGB"), NumberObject(1),
        ByteStringObject(bytes([0, 0, 0, 200, 40, 40])),
    ])
    add_page(writer, reference)

    response = extract(client, pdf_bytes(writer))

    assert response.status_code == 200, response.text
    with Image.open(BytesIO(response.content)) as picture:
        assert picture.convert("RGB").getpixel((3, 3)) == (200, 40, 40)
