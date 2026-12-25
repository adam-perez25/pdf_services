"""The documents folder: organizer/sign uploads referred to by id, the
sweeper that removes expired files, and protect_from_sweeper for job files
that are still in use. The folder itself is config.DOCUMENTS_DIR.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import threading
import time

from fastapi import HTTPException, UploadFile
import pypdfium2

from app import config
from app.errors import logger


DOCUMENT_ID_PATTERN = re.compile(r"[0-9a-f]{32}")


# Work files of requests that are still being processed (a long compression,
# a big ZIP). The sweeper skips them, so a job that runs longer than
# DOCUMENT_TTL_SECONDS does not lose its files halfway.
ACTIVE_JOB_FILES: set[Path] = set()
ACTIVE_JOB_LOCK = threading.Lock()


@contextmanager
def protect_from_sweeper(*paths: Path):
    with ACTIVE_JOB_LOCK:
        ACTIVE_JOB_FILES.update(paths)
    try:
        yield
    finally:
        with ACTIVE_JOB_LOCK:
            ACTIVE_JOB_FILES.difference_update(paths)
        # The download starts right after; a fresh mtime gives it a full TTL
        # before the sweeper may remove a file whose cleanup never ran.
        for path in paths:
            try:
                os.utime(path)
            except FileNotFoundError:
                pass


STORAGE_FULL_MESSAGE = (
    "El servidor no tiene espacio para guardar más documentos ahora mismo. "
    "Inténtalo de nuevo en unos minutos."
)
# Uploads are checked and written one at a time, so two of them cannot both
# take the last free space.
STORE_LOCK = threading.Lock()


def stored_uploads_size(folder: Path) -> int:
    """Bytes of the stored uploads. Job files (a big split ZIP...) live in the
    same folder but go away on their own, so they do not use up the quota; the
    free disk floor still covers them."""
    total = 0
    for path in folder.iterdir():
        if path.suffix != ".pdf" or not DOCUMENT_ID_PATTERN.fullmatch(path.stem):
            continue
        try:
            total += path.stat().st_size
        except FileNotFoundError:
            pass  # removed while we were counting
    return total


def store_document(file: UploadFile, size: int, path: Path) -> None:
    """Copy an upload of `size` bytes to `path`, or answer 507 if the stored
    uploads would pass DOCUMENTS_MAX_MB or the disk drop below its free floor."""
    with STORE_LOCK:
        if (
            stored_uploads_size(config.DOCUMENTS_DIR) + size > config.DOCUMENTS_MAX_MB * 1024 * 1024
            or shutil.disk_usage(config.DOCUMENTS_DIR).free - size < config.DOCUMENTS_MIN_FREE_MB * 1024 * 1024
        ):
            raise HTTPException(status_code=507, detail=STORAGE_FULL_MESSAGE)
        with path.open("wb") as destination:
            shutil.copyfileobj(file.file, destination)


# The page organizer uploads a PDF once and then refers to it by id, so
# thumbnails, previews and the final save never upload the file again.
# Documents live in a temporary folder and are removed after the download, after
# DOCUMENT_TTL_SECONDS without use, or when the page asks for it.
def get_document_path(document_id: str) -> Path:
    if not DOCUMENT_ID_PATTERN.fullmatch(document_id):
        raise HTTPException(status_code=404, detail="Documento no encontrado.")
    path = config.DOCUMENTS_DIR / f"{document_id}.pdf"
    try:
        # Refresh the last-use time; unlike Path.touch this never recreates a
        # file that another request has just deleted.
        os.utime(path)
    except FileNotFoundError:
        raise document_gone() from None
    return path


def document_gone() -> HTTPException:
    # 410 tells the page the upload expired, so it can send the file again.
    return HTTPException(
        status_code=410,
        detail="El documento ha caducado. Vuelve a seleccionar el PDF.",
    )


def open_pdfium_document(path: Path) -> pypdfium2.PdfDocument:
    try:
        return pypdfium2.PdfDocument(path)
    except Exception:
        if not path.exists():
            raise document_gone() from None
        raise


def remove_expired_documents(max_age: float | None = None) -> None:
    # Read at call time, so the configured (or monkeypatched) TTL applies.
    limit = time.time() - (config.DOCUMENT_TTL_SECONDS if max_age is None else max_age)
    for path in config.DOCUMENTS_DIR.iterdir():
        # Holding the lock keeps a job from registering a file between the
        # check and the unlink.
        with ACTIVE_JOB_LOCK:
            if path in ACTIVE_JOB_FILES:
                continue
            try:
                if path.stat().st_mtime < limit:
                    path.unlink()
            except OSError:
                # Already gone, or (on Windows) still open by a request.
                pass


def sweep_documents_forever() -> None:
    while True:
        time.sleep(config.DOCUMENT_SWEEP_SECONDS)
        try:
            remove_expired_documents()
        except Exception:
            logger.exception("No se pudieron limpiar los documentos temporales.")


# The scratch folders this app makes for Ghostscript, OCR and LibreOffice: its
# own prefix plus the 8 characters mkdtemp adds, so nothing else can match.
SCRATCH_FOLDER_NAME = re.compile(r"pdf-toolkit-(?:gs|ocr|office)-[a-z0-9_]{8}")


def remove_leftover_scratch_folders() -> None:
    """A crash or a kill leaves them behind; only safe to call at startup."""
    for path in config.TEMP_DIR.iterdir():
        if SCRATCH_FOLDER_NAME.fullmatch(path.name) and path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)


def start_document_sweeper() -> None:
    # Anything left from a previous run (crash, `docker restart`) is stale.
    remove_expired_documents(max_age=0)
    remove_leftover_scratch_folders()
    threading.Thread(target=sweep_documents_forever, daemon=True).start()
