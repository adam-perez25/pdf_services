"""Extract images: the pictures embedded in a PDF, not renders of its pages.

A JPEG or JPEG 2000 picture comes out exactly as it is stored; anything else
(or a picture with a soft mask) is rebuilt as PNG, or TIFF for CMYK. The PDF
is untrusted, so sizes are checked from the image dictionary before decoding,
pypdf caps what a compressed stream may inflate to, and the number of images,
the output size, the free disk and the time are all limited
(config.EXTRACT_IMAGES_*). Images written inline in a page's content stream
are not extracted.
"""
from collections import deque
import hashlib
from io import BytesIO
from pathlib import Path
import shutil
import time
import zipfile

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, StreamObject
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


def reference_key(value):
    """What identifies an object reached twice (a shared image, a form cycle)."""
    if isinstance(value, IndirectObject):
        return value.idnum, value.generation
    return id(value)


def find_images(reader: PdfReader) -> list[tuple[int, StreamObject]]:
    """(page number, image) for every image object, once, in page order.

    Looks in the resources of each page and of the forms they draw, without
    decoding anything. Shared resources and forms are only walked once.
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
                item = xobjects[name]
                if not isinstance(item, StreamObject):
                    continue
                if item.get("/Subtype") == "/Form":
                    pending.append(item)
                elif item.get("/Subtype") == "/Image":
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


def declared_pixels(image: StreamObject) -> int:
    """Pixels the image dictionary declares (0 for a broken one)."""
    try:
        return max(0, int(image["/Width"])) * max(0, int(image["/Height"]))
    except (KeyError, TypeError, ValueError):
        return 0


def stored_format(image: StreamObject) -> tuple[str, tuple[bytes, ...]] | None:
    """The image file format the stream already holds, if it can be copied as is."""
    if soft_mask(image) is not None:
        return None  # the transparency would be lost
    filters = image.get("/Filter")
    filters = filters.get_object() if filters is not None else None
    if isinstance(filters, ArrayObject):
        filters = filters[-1] if filters else None
    return STORED_FORMATS.get(filters)


def pixels_to_decode(image: StreamObject) -> int:
    if stored_format(image) is not None:
        return 0
    mask = soft_mask(image)
    return max(declared_pixels(image), declared_pixels(mask) if mask is not None else 0)


def image_bytes(image: StreamObject) -> tuple[bytes, str]:
    """The image as a file, and its extension. Raises if it cannot be read."""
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
        picture = image.decode_as_image()
        if picture is None:
            raise ValueError("pypdf could not decode the image")
        output = BytesIO()
        if picture.mode == "CMYK":
            picture.save(output, format="TIFF", compression="tiff_adobe_deflate")
            return output.getvalue(), "tif"
        picture.save(output, format="PNG")
        return output.getvalue(), "png"
    finally:
        release_decoded(image)


def release_decoded(value, depth: int = 0) -> None:
    """Drop what pypdf decompressed for an image: itself, its soft mask,
    palette and so on. pypdf keeps it on each object, which with many images
    would add up to far more than the file."""
    if isinstance(value, StreamObject) and hasattr(value, "decoded_self"):
        value.decoded_self = None
    if depth >= 4:
        return
    if isinstance(value, DictionaryObject):
        children = value.values()
    elif isinstance(value, ArrayObject):
        children = value
    else:
        return
    for child in children:
        release_decoded(child.get_object(), depth + 1)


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


def write_images(images, base: str, digits: int, zip_path: Path):
    """Extract the images into zip_path, or keep the only one in memory.

    Returns (count, skipped, single) where single is (name, data, extension)
    when there is exactly one image (and no ZIP).
    """
    deadline = time.monotonic() + config.EXTRACT_IMAGES_TIMEOUT_SECONDS
    archive = None
    first = None
    per_page: dict[int, int] = {}
    hashes = set()
    total_bytes = 0
    skipped = 0
    try:
        for done, (page_number, image) in enumerate(images):
            cancellation.raise_if_cancelled()
            if time.monotonic() > deadline:
                raise HTTPException(
                    status_code=504,
                    detail=(
                        f"La extracción tardó demasiado y se ha cancelado tras {done} de "
                        f"{len(images)} imágenes. Divide el PDF y extrae las imágenes por partes."
                    ),
                )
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
            # Images over the pixel cap are skipped, so they need no memory.
            sizes = (pixels_to_decode(image) for _, image in images)
            biggest = max((pixels for pixels in sizes if pixels <= IMAGE_MAX_PIXELS), default=0)
            floor = 0 if estimate else decoded_image_mb(biggest)
            with heavy_jobs.heavy_job(floor, [file]):
                count, skipped, single = write_images(images, base, digits, zip_path)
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
