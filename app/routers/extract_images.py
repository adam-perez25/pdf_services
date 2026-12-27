"""Extract images: the pictures embedded in a PDF, not renders of its pages.

A JPEG or JPEG 2000 picture comes out exactly as it is stored; anything else
(or a picture with a soft mask or an explicit mask) is rebuilt as PNG, or TIFF
for CMYK. The PDF is untrusted, so sizes are checked before decoding (the
dictionary's, and the header's of an embedded JPEG), pypdf caps what a compressed stream may inflate to, and the number of images,
the output size, the free disk and the time are all limited
(config.EXTRACT_IMAGES_*). Images written inline in a page's content stream, or
used only by annotations or patterns, are not extracted.
"""
from collections import deque
import hashlib
from io import BytesIO
from pathlib import Path
import shutil
import time
import zipfile
import zlib

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from PIL import Image, ImageChops
from pypdf import PdfReader, apply_configuration, get_configuration
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    EncodedStreamObject,
    IndirectObject,
    NameObject,
    NumberObject,
    StreamObject,
)
from starlette.background import BackgroundTask

from app import cancellation, config, heavy_jobs
from app.documents import protect_from_sweeper
from app.errors import is_disk_full, logger, processing_error
from app.heavy_jobs import decoded_image_mb, job_estimate_mb
from app.image_helpers import IMAGE_MAX_PIXELS
from app.pdf_helpers import open_pdf_reader
from app.uploads import (
    check_upload_sizes,
    clean_base_name,
    content_disposition,
    file_download,
    new_job_paths,
    upload_size,
)


router = APIRouter()


NO_IMAGES_MESSAGE = (
    "Este PDF no contiene imágenes incrustadas. Para convertir sus páginas en imágenes "
    "usa la herramienta «PDF a imágenes»."
)
ALL_SKIPPED_MESSAGE = (
    "No se pudo extraer ninguna imagen: están dañadas, usan un formato no admitido "
    "o son demasiado grandes."
)
DISK_FULL_MESSAGE = (
    "No hay espacio suficiente en el disco temporal del servidor para extraer las imágenes "
    "de este PDF. Inténtalo más tarde."
)
MEDIA_TYPES = {"jpg": "image/jpeg", "jp2": "image/jp2", "png": "image/png", "tif": "image/tiff"}
# Filters whose data is already an image file, with the bytes it must start with.
STORED_FORMATS = {
    "/DCTDecode": ("jpg", (b"\xff\xd8",)),
    "/JPXDecode": ("jp2", (b"\x00\x00\x00\x0cjP  ", b"\xff\x4f\xff\x51")),
}
# The entries of an image (and of what they point to) that decoding reads
# streams through: see release_decoded.
DECODED_KEYS = ("/SMask", "/Mask", "/ColorSpace", "/DecodeParms", "/JBIG2Globals", "/Alternate")
# Colour spaces and filter parameters are short arrays; the rest is not used.
DECODED_ARRAY_ITEMS = 32


def reference_key(value):
    """What identifies an object reached twice (a shared image, a form cycle)."""
    if isinstance(value, IndirectObject):
        return value.idnum, value.generation
    return id(value)


def find_images(reader: PdfReader) -> list[tuple[int, StreamObject | None]]:
    """(page number, image) for every image object, once, in page order.

    Looks in the resources of each page and of the forms they draw, without
    decoding anything. Shared resources and forms are only walked once. An
    object that cannot even be read is listed as None, to be counted as skipped.
    """
    found = []
    seen = set()
    for page_number, page in enumerate(reader.pages, start=1):
        cancellation.raise_if_cancelled()
        pending = deque([page])
        while pending:
            holder = pending.popleft()
            resources = holder.get("/Resources")
            resources = resources.get_object() if resources is not None else None
            if not isinstance(resources, DictionaryObject) or "/XObject" not in resources:
                continue
            xobjects = resources["/XObject"]
            key = reference_key(resources.raw_get("/XObject"))
            if key in seen or not isinstance(xobjects, DictionaryObject):
                continue
            seen.add(key)
            for name in xobjects:
                key = reference_key(xobjects.raw_get(name))
                if key in seen:
                    continue
                seen.add(key)
                try:
                    item = xobjects[name]
                except MemoryError:
                    raise
                except Exception as error:
                    logger.warning("Could not read an object on page %d: %s", page_number, error)
                    item = None
                if item is not None and not isinstance(item, StreamObject):
                    continue
                if item is not None and item.get("/Subtype") == "/Form":
                    pending.append(item)
                elif item is None or item.get("/Subtype") == "/Image":
                    found.append((page_number, item))
                    if len(found) > config.EXTRACT_IMAGES_MAX_IMAGES:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"El PDF tiene más de {config.EXTRACT_IMAGES_MAX_IMAGES} imágenes, "
                                "el máximo que se puede extraer. Divídelo y extrae las imágenes por partes."
                            ),
                        )
    return found


def soft_mask(image: StreamObject) -> StreamObject | None:
    mask = image.get("/SMask")
    mask = mask.get_object() if mask is not None else None
    return mask if isinstance(mask, StreamObject) else None


def stencil_mask(image: StreamObject) -> StreamObject | None:
    """The 1 bit explicit /Mask of an image (a soft mask takes precedence)."""
    if soft_mask(image) is not None:
        return None
    mask = image.get("/Mask")
    mask = mask.get_object() if mask is not None else None
    if isinstance(mask, StreamObject) and mask.get("/ImageMask") == True:  # noqa: E712
        return mask
    return None


def colour_key(image: StreamObject) -> list[tuple[int, int]] | None:
    """The [min max] ranges per component of a colour key /Mask.

    Only the plain case is applied, where the decoded pixels are the stored
    samples: 8 bit /DeviceGray or /DeviceRGB without /Decode.
    """
    if soft_mask(image) is not None or "/Decode" in image or image.get("/BitsPerComponent") != 8:
        return None
    mask = image.get("/Mask")
    mask = mask.get_object() if mask is not None else None
    color_space = image.get("/ColorSpace")
    color_space = color_space.get_object() if color_space is not None else None
    components = {"/DeviceGray": 1, "/DeviceRGB": 3}.get(color_space) if isinstance(color_space, str) else None
    if not isinstance(mask, ArrayObject) or components is None or len(mask) != 2 * components:
        return None
    values = [value.get_object() for value in mask]
    if not all(isinstance(value, int) for value in values):
        return None
    return list(zip(values[::2], values[1::2]))


def declared_pixels(image: StreamObject) -> int:
    """Pixels the image dictionary declares (0 for a broken one)."""
    try:
        return max(0, int(image["/Width"])) * max(0, int(image["/Height"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0


def last_filter(image: StreamObject) -> str | None:
    filters = image.get("/Filter")
    filters = filters.get_object() if filters is not None else None
    if isinstance(filters, ArrayObject):
        filters = filters[-1].get_object() if filters else None
    return filters if isinstance(filters, str) else None


def real_pixels(image: StreamObject) -> int:
    """The declared pixels, or more if the header of the embedded JPEG or
    JPEG 2000 says so: that is the size it really decodes to.

    Reading that header can mean decompressing the stream, and many images may
    share one mask, so the answer is kept on the object.
    """
    pixels = getattr(image, "_real_pixels", None)
    if pixels is None:
        pixels = image._real_pixels = measure_pixels(image)
    return pixels


def measure_pixels(image: StreamObject) -> int:
    pixels = declared_pixels(image)
    if last_filter(image) not in STORED_FORMATS:
        return pixels
    try:
        with Image.open(BytesIO(image.get_data()), formats=("JPEG", "JPEG2000")) as header:
            return max(pixels, header.width * header.height)
    except (Image.DecompressionBombWarning, Image.DecompressionBombError):
        return IMAGE_MAX_PIXELS + 1
    except Exception:
        return pixels  # decoding it will fail and the image is skipped


def stored_format(image: StreamObject) -> tuple[str, tuple[bytes, ...]] | None:
    """The image file format the stream already holds, if it can be copied as is."""
    if soft_mask(image) is not None or stencil_mask(image) is not None or colour_key(image) is not None:
        return None  # the transparency would be lost
    return STORED_FORMATS.get(last_filter(image))


def pixels_to_decode(image: StreamObject) -> int:
    if stored_format(image) is not None:
        return 0
    mask = soft_mask(image) or stencil_mask(image)
    return max(real_pixels(image), real_pixels(mask) if mask is not None else 0)


def reservation_pixels(image: StreamObject | None) -> int:
    """pixels_to_decode for the memory reservation; a broken image needs none,
    it is skipped later."""
    if image is None:
        return 0
    try:
        try:
            return pixels_to_decode(image)
        finally:
            release_decoded(image)
    except MemoryError:
        raise
    except Exception:
        return 0


def decode_without_soft_mask(image: StreamObject):
    """decode_as_image ignoring /SMask: pypdf drops a mask of another size
    without saying so, so masks are applied here."""
    mask = image.pop("/SMask", None)
    try:
        picture = image.decode_as_image()
    finally:
        if mask is not None:
            image[NameObject("/SMask")] = mask
    if picture is None:
        raise ValueError("pypdf could not decode the image")
    return picture


def stencil_alpha(mask: StreamObject) -> Image.Image:
    """The alpha channel of a stencil mask: sample 0 paints, 1 leaves out,
    the other way round with /Decode [1 0]."""
    decode = mask.pop("/Decode", None)
    bits = mask.get("/BitsPerComponent")
    if bits is None:  # optional in a stencil, but pypdf assumes 8
        mask[NameObject("/BitsPerComponent")] = NumberObject(1)
    try:
        samples = decode_without_soft_mask(mask).convert("L")
    finally:
        if decode is not None:
            mask[NameObject("/Decode")] = decode
        if bits is None:
            del mask["/BitsPerComponent"]
    if decode is not None and list(decode.get_object()) == [1, 0]:
        return samples
    return ImageChops.invert(samples)


def colour_key_alpha(picture: Image.Image, ranges: list[tuple[int, int]]) -> Image.Image:
    """Transparent where every component is inside its range."""
    matched = None
    for band, (low, high) in zip(picture.split(), ranges):
        inside = band.point([255 if low <= value <= high else 0 for value in range(256)])
        matched = inside if matched is None else ImageChops.darker(matched, inside)
    return ImageChops.invert(matched)


def decode_with_transparency(image: StreamObject):
    picture = decode_without_soft_mask(image)
    ranges = colour_key(image)
    mask = soft_mask(image)
    stencil = stencil_mask(image)
    if mask is not None:
        alpha = decode_without_soft_mask(mask).convert("L")
    elif stencil is not None:
        alpha = stencil_alpha(stencil)
    elif ranges is not None and len(picture.getbands()) == len(ranges):
        alpha = colour_key_alpha(picture, ranges)
    else:
        return picture
    if picture.mode not in ("L", "LA", "RGB", "RGBA"):
        picture = picture.convert("L" if picture.mode == "1" else "RGB")
    if alpha.size != picture.size:
        # A mask larger than the picture holds the detail (scanned pages with a
        # small colour layer), so the picture grows to it; the mask's pixels are
        # already within the cap. Otherwise the mask takes the picture's size.
        if alpha.width >= picture.width and alpha.height >= picture.height:
            picture = picture.resize(alpha.size)
        else:
            alpha = alpha.resize(picture.size)
    picture.putalpha(alpha)
    return picture


# Decoded bytes a pixel may need (CMYK, or 16 bit RGB rounded up).
MAX_SAMPLE_BYTES_PER_PIXEL = 8
# From here on (75 MB of RGB) a decode reserves double.
BIG_DECODE_PIXELS = 25_000_000


def room_to_decode(pixels: int):
    """pypdf stops inflating a stream at 75 MB, which a large colour scan
    passes. The image's own size was already checked against the pixel cap, so
    it may inflate as far as that size needs, and no further."""
    current = get_configuration()
    needed = pixels * MAX_SAMPLE_BYTES_PER_PIXEL
    names = (
        "zlib_maximum_output_length",
        "lzw_maximum_output_length",
        "run_length_maximum_output_length",
        "ascii85_maximum_output_length",
        "image_maximum_buffer_size",
        "stream_decoding_work_maximum_length",
    )
    return apply_configuration(**{name: max(getattr(current, name), needed) for name in names})


def palette_readable(image: StreamObject) -> StreamObject:
    """pypdf only applies the palette of an indexed image whose last filter is
    Flate or run length; with any other it comes out black. Such an image is
    handed over recompressed with Flate."""
    colour_space = image.get("/ColorSpace")
    colour_space = colour_space.get_object() if colour_space is not None else None
    indexed = isinstance(colour_space, ArrayObject) and colour_space[:1] == ["/Indexed"]
    if not indexed or last_filter(image) not in ("/ASCIIHexDecode", "/ASCII85Decode", "/LZWDecode"):
        return image
    plain = EncodedStreamObject()
    for key in image:
        if key not in ("/Filter", "/DecodeParms", "/Length"):
            plain[NameObject(key)] = image.raw_get(key)
    plain[NameObject("/Filter")] = NameObject("/FlateDecode")
    plain._data = zlib.compress(image.get_data(), 1)
    return plain


def image_bytes(image: StreamObject | None) -> tuple[bytes, str]:
    """The image as a file, and its extension. Raises if it cannot be read."""
    if image is None:
        raise ValueError("the image object cannot be read")
    try:
        stored = stored_format(image)
        if stored is not None:
            extension, signatures = stored
            data = image.get_data()
            if not data.startswith(signatures):
                raise ValueError("the stream is not the image file its filter names")
            return data, extension

        # Checked before anything is decompressed.
        mask = soft_mask(image)
        if mask is not None and soft_mask(mask) is not None:
            raise ValueError("a soft mask with its own soft mask")
        if pixels_to_decode(image) > IMAGE_MAX_PIXELS:
            raise ValueError("image over the pixel limit")
        with room_to_decode(pixels_to_decode(image)):
            picture = decode_with_transparency(palette_readable(image))
        output = BytesIO()
        if picture.mode == "CMYK":
            picture.save(output, format="TIFF", compression="tiff_adobe_deflate")
            return output.getvalue(), "tif"
        picture.save(output, format="PNG")
        return output.getvalue(), "png"
    finally:
        release_decoded(image)


def release_decoded(image: StreamObject) -> None:
    """Drop what pypdf decompressed for an image: itself, its masks, palette
    and so on. pypdf keeps it on each object, which with many images would add
    up to far more than the file.

    Only what decoding reads is followed, and each object once: the dictionary
    is untrusted and may repeat references without end.
    """
    pending = [image]
    seen = set()
    while pending:
        value = pending.pop()
        key = reference_key(value)
        if key in seen:
            continue
        seen.add(key)
        value = value.get_object()
        if isinstance(value, StreamObject) and hasattr(value, "decoded_self"):
            value.decoded_self = None
        if isinstance(value, DictionaryObject):
            pending.extend(value.raw_get(name) for name in DECODED_KEYS if name in value)
        elif isinstance(value, ArrayObject):
            pending.extend(value[:DECODED_ARRAY_ITEMS])


def check_output(total_bytes: int, part_bytes: int) -> None:
    """Called with each image before it is written."""
    if total_bytes > config.EXTRACT_IMAGES_MAX_MB * 1024 * 1024:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Las imágenes ocuparían en total más del máximo de {config.EXTRACT_IMAGES_MAX_MB} MB. "
                "Divide el PDF y extrae las imágenes por partes."
            ),
        )
    free = shutil.disk_usage(config.DOCUMENTS_DIR).free
    if free - part_bytes < config.EXTRACT_IMAGES_MIN_FREE_MB * 1024 * 1024:
        raise HTTPException(status_code=507, detail=DISK_FULL_MESSAGE)


def check_time(deadline: float, done: int, total: int) -> None:
    """Called before each image: stops a cancelled or too slow extraction."""
    cancellation.raise_if_cancelled()
    if time.monotonic() > deadline:
        raise HTTPException(
            status_code=504,
            detail=(
                f"La extracción tardó demasiado y se ha cancelado tras {done} de "
                f"{total} imágenes. Divide el PDF y extrae las imágenes por partes."
            ),
        )


def biggest_decode(images, deadline: float) -> int:
    """The pixels of the largest image that will be decoded.

    Finding them can decompress streams, so the time limit applies here too.
    """
    biggest = 0
    for _, image in images:
        check_time(deadline, 0, len(images))
        pixels = reservation_pixels(image)
        # Images over the pixel cap are skipped, so they need no memory.
        if pixels <= IMAGE_MAX_PIXELS:
            biggest = max(biggest, pixels)
    return biggest


def write_images(images, base: str, digits: int, zip_path: Path, deadline: float):
    """Extract the images into zip_path, or keep the only one in memory.

    Returns (count, skipped, single) where single is (name, data, extension)
    when there is exactly one image (and no ZIP).
    """
    archive = None
    first = None
    per_page: dict[int, int] = {}
    hashes = set()
    total_bytes = 0
    skipped = 0
    try:
        for done, (page_number, image) in enumerate(images):
            check_time(deadline, done, len(images))
            try:
                data, extension = image_bytes(image)
            except (HTTPException, MemoryError):
                raise
            except Exception as error:
                # One bad or oversized image must not lose the others.
                logger.warning("Skipped an image on page %d: %s", page_number, error)
                skipped += 1
                continue
            digest = hashlib.sha256(data).digest()
            if digest in hashes:
                continue  # the same picture stored more than once
            hashes.add(digest)
            total_bytes += len(data)
            check_output(total_bytes, len(data))
            per_page[page_number] = per_page.get(page_number, 0) + 1
            name = f"{base}-page-{page_number:0{digits}d}-img-{per_page[page_number]}.{extension}"
            if first is None:
                first = (name, data, extension)
                continue
            if archive is None:
                # Images are already compressed, so they are stored as is.
                archive = zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED)
                archive.writestr(first[0], first[1])
            archive.writestr(name, data)
    finally:
        if archive is not None:
            archive.close()
    return len(hashes), skipped, first if archive is None else None


@router.post("/api/extract-images")
def extract_images(
    request: Request,
    file: UploadFile = File(...),
    base_name: str = Form(""),
):
    """Extract the images embedded in a PDF.

    The files are named <base_name>-page-NNN-img-M.<ext> (NNN is the first page
    that shows the image) and returned as a ZIP; a single image is returned as
    a plain file. X-Image-Count and X-Skipped-Count say how many were extracted
    and how many could not be.
    """
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="El archivo debe ser un PDF.")
    check_upload_sizes([file])

    base = clean_base_name(base_name or Path(file.filename).stem, "imagenes")
    if base.lower().endswith(".pdf"):
        base = base[:-4]
    (zip_path,) = new_job_paths(".zip")

    try:
        estimate = job_estimate_mb("extract-images", upload_size(file))
        with cancellation.cancellable_job(request), heavy_jobs.heavy_job(estimate, [file]), \
                protect_from_sweeper(zip_path):
            reader = open_pdf_reader(file.file)
            digits = max(3, len(str(len(reader.pages))))
            images = find_images(reader)
            if not images:
                raise HTTPException(status_code=400, detail=NO_IMAGES_MESSAGE)
            # A tiny file can still declare a huge image. A big file already has
            # its reservation, and one job never waits while holding another.
            deadline = time.monotonic() + config.EXTRACT_IMAGES_TIMEOUT_SECONDS
            biggest = biggest_decode(images, deadline)
            # Undoing a PNG predictor on a big scan takes about twice the usual
            # memory per pixel.
            floor = 0 if estimate else decoded_image_mb(biggest * (2 if biggest > BIG_DECODE_PIXELS else 1))
            queued_at = time.monotonic()
            with heavy_jobs.heavy_job(floor, [file]):
                # Waiting for memory is not extraction time.
                deadline += time.monotonic() - queued_at
                count, skipped, single = write_images(images, base, digits, zip_path, deadline)
            if not count:
                raise HTTPException(status_code=400, detail=ALL_SKIPPED_MESSAGE)
    except HTTPException:
        zip_path.unlink(missing_ok=True)
        raise
    except Exception as error:
        zip_path.unlink(missing_ok=True)
        if is_disk_full(error):
            logger.warning("Disk full while extracting images: %s", error)
            raise HTTPException(status_code=507, detail=DISK_FULL_MESSAGE) from error
        raise processing_error("No se pudieron extraer las imágenes del PDF.", error) from error
    finally:
        file.file.close()

    headers = {"X-Image-Count": str(count), "X-Skipped-Count": str(skipped)}
    if single is not None:
        name, data, extension = single
        return Response(
            content=data,
            media_type=MEDIA_TYPES[extension],
            headers={**headers, "Content-Disposition": content_disposition(name)},
        )
    return file_download(
        zip_path,
        f"{base}-images.zip",
        "application/zip",
        headers=headers,
        background=BackgroundTask(zip_path.unlink, missing_ok=True),
    )
