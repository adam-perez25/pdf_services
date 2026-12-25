"""One TIFF can hold thousands of pages in a small file: their total is capped."""
from io import BytesIO

from PIL import Image
import pytest

import app.config as config
import app.routers.images as images_router


def tiff(frames: int, size: tuple[int, int] = (100, 100)) -> bytes:
    images = [Image.new("L", size, 255) for _ in range(frames)]
    output = BytesIO()
    images[0].save(output, format="TIFF", save_all=True, append_images=images[1:], compression="tiff_deflate")
    return output.getvalue()


def convert(client, *files: bytes):
    return client.post(
        "/api/images-to-pdf", files=[("images", (f"{index}.tif", data)) for index, data in enumerate(files)]
    )


@pytest.fixture
def nothing_is_decoded(monkeypatch):
    monkeypatch.setattr(images_router, "image_page", lambda frame: pytest.fail("must not decode"))


def test_frames_are_capped_across_all_the_tiffs(client, monkeypatch, nothing_is_decoded):
    monkeypatch.setattr(config, "TIFF_MAX_FRAMES", 5)

    response = convert(client, tiff(3), tiff(3))

    assert response.status_code == 400
    assert "5 páginas" in response.json()["detail"]


def test_total_pixels_are_capped(client, monkeypatch, nothing_is_decoded):
    monkeypatch.setattr(config, "TIFF_MAX_MEGAPIXELS", 2)

    response = convert(client, tiff(3, (1000, 1000)))

    assert response.status_code == 400
    assert "2 millones de píxeles" in response.json()["detail"]


def test_tiffs_within_the_limits_are_converted(client, monkeypatch):
    monkeypatch.setattr(config, "TIFF_MAX_FRAMES", 6)
    monkeypatch.setattr(config, "TIFF_MAX_MEGAPIXELS", 1)

    assert convert(client, tiff(3), tiff(3)).status_code == 200


@pytest.mark.parametrize("length", [156, 228])  # cut inside a later frame's header
def test_a_damaged_tiff_is_named_in_the_error(client, length):
    response = convert(client, tiff(1), tiff(3)[:length])

    assert response.status_code == 400
    assert response.json()["detail"] == "El archivo 1.tif no es una imagen válida."
