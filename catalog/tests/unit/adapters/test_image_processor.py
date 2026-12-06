"""PillowImageProcessor against real images generated in memory."""

import io

import pytest
from PIL import Image

from adapters.image_processor import MAX_EDGE_PX, PillowImageProcessor
from domain.exceptions import ValidationError


def _encode(image: Image.Image, fmt: str, **save_kwargs) -> bytes:
    out = io.BytesIO()
    image.save(out, format=fmt, **save_kwargs)
    return out.getvalue()


def _open(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


@pytest.fixture
def processor():
    return PillowImageProcessor()


def test_large_photo_is_scaled_down_to_the_max_edge_as_webp(processor):
    photo = _encode(Image.new("RGB", (4000, 3000), (200, 120, 40)), "JPEG", quality=95)

    result = processor.prepare_product_image(photo)

    assert (result.content_type, result.extension) == ("image/webp", "webp")
    assert (result.width, result.height) == (MAX_EDGE_PX, 900)  # aspect ratio kept
    decoded = _open(result.data)
    assert decoded.format == "WEBP" and decoded.size == (MAX_EDGE_PX, 900)
    assert len(result.data) < len(photo)


def test_small_images_are_never_enlarged(processor):
    result = processor.prepare_product_image(_encode(Image.new("RGB", (300, 200), "white"), "PNG"))

    assert (result.width, result.height) == (300, 200)


def test_tall_images_scale_by_their_height(processor):
    result = processor.prepare_product_image(_encode(Image.new("RGB", (1000, 3000), "white"), "PNG"))

    assert (result.width, result.height) == (400, MAX_EDGE_PX)


def test_png_transparency_is_kept(processor):
    clear = Image.new("RGBA", (50, 50), (0, 0, 0, 0))

    result = processor.prepare_product_image(_encode(clear, "PNG"))

    decoded = _open(result.data)
    assert decoded.mode == "RGBA"
    assert decoded.getpixel((0, 0))[3] == 0


def test_phone_photo_rotation_is_applied_and_metadata_dropped(processor):
    # A 400x200 photo whose EXIF says "rotate 90°" should come out 200x400.
    photo = Image.new("RGB", (400, 200), "white")
    exif = photo.getexif()
    exif[0x0112] = 6  # Orientation: rotate 90° clockwise to display
    exif[0x010F] = "PhoneMaker"  # Make
    data = _encode(photo, "JPEG", exif=exif.tobytes())

    result = processor.prepare_product_image(data)

    assert (result.width, result.height) == (200, 400)
    assert len(_open(result.data).getexif()) == 0


@pytest.mark.parametrize(
    "data",
    [
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,  # PNG signature, garbage after
        b"\xff\xd8\xff\xe0" + b"broken jpeg",
        b"not an image at all",
    ],
)
def test_unreadable_files_are_refused(processor, data):
    with pytest.raises(ValidationError):
        processor.prepare_product_image(data)


def test_other_real_formats_are_refused(processor):
    gif = _encode(Image.new("RGB", (10, 10), "white"), "GIF")

    with pytest.raises(ValidationError, match="JPG, PNG or WebP"):
        processor.prepare_product_image(gif)


# --- Review fixes -----------------------------------------------------------


def test_16_bit_grayscale_png_is_converted_not_a_500(processor):
    gradient = Image.new("I;16", (64, 32))
    gradient.putdata([(x * 1000) % 65535 for x in range(64 * 32)])

    result = processor.prepare_product_image(_encode(gradient, "PNG"))

    decoded = _open(result.data)
    assert decoded.format == "WEBP" and decoded.size == (64, 32)
    assert decoded.getextrema() != ((255, 255), (255, 255), (255, 255))  # not blown out to white


def test_palette_png_with_alpha_keeps_transparency(processor):
    palette = Image.new("RGBA", (20, 20), (0, 0, 0, 0)).convert("PA")

    result = processor.prepare_product_image(_encode(palette.convert("RGBA").convert("P"), "PNG", transparency=0))

    assert _open(result.data).mode == "RGBA"


def test_errors_after_decoding_are_a_validation_error_not_a_500(processor, monkeypatch):
    import adapters.image_processor as module

    def _bad_exif(image):
        raise ValueError("corrupt EXIF orientation")

    monkeypatch.setattr(module.ImageOps, "exif_transpose", _bad_exif)

    with pytest.raises(ValidationError, match="couldn't be read"):
        processor.prepare_product_image(_encode(Image.new("RGB", (10, 10), "white"), "JPEG"))


def test_over_the_pixel_limit_is_refused_before_decoding(processor, monkeypatch):
    import adapters.image_processor as module

    monkeypatch.setattr(module, "MAX_SOURCE_PIXELS", 99)

    with pytest.raises(ValidationError, match="megapixels"):
        processor.prepare_product_image(_encode(Image.new("RGB", (10, 10), "white"), "PNG"))
