"""Error helpers shared by the endpoints: Spanish messages for users, raw
errors only in the server log.
"""
import errno
import logging

from fastapi import HTTPException


logger = logging.getLogger("uvicorn.error")


def processing_error(message: str, error: Exception) -> HTTPException:
    # The raw error can expose internals (paths, library messages), so users
    # only get the Spanish message and the details go to the server log.
    logger.warning(message, exc_info=error)
    return HTTPException(status_code=400, detail=message)


ENCRYPTED_PDF_MESSAGE = (
    "Este PDF está protegido con contraseña. Desbloquéalo antes de usar esta herramienta."
)


def encrypted_pdf() -> HTTPException:
    return HTTPException(status_code=400, detail=ENCRYPTED_PDF_MESSAGE)


def is_disk_full(error: BaseException | None) -> bool:
    # Closing a ZIP after a failed write can raise a second error, so the
    # original one may be further down the context chain.
    while error is not None:
        if isinstance(error, OSError) and error.errno == errno.ENOSPC:
            return True
        error = error.__context__
    return False
