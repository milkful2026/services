"""Resizes uploaded product images for the app.

The app shows a product image as a small square thumbnail (56-72 px in
lists and the cart) and as a full-width 16:9 banner on the product
screen (about 1080 px wide on a 3x phone), cropping to fit either way. So
one image is enough: the longest side is scaled down to MAX_EDGE_PX (never
up), the photo is turned the right way up (phone cameras record rotation
as EXIF metadata, which many viewers ignore), the metadata is dropped
(including any GPS location), and it's saved as WebP, which is much
smaller than JPEG/PNG at the same quality and keeps PNG transparency.
Nothing is cropped here: the app crops to each shape itself.

Decoding also proves the file really is an image: anything Pillow can't
read as a JPEG, PNG or WebP is refused.
"""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from domain.exceptions import ValidationError

MAX_EDGE_PX = 1200
WEBP_QUALITY = 82
# Refuse "decompression bomb" files (a small upload that expands to a huge
# image in memory). 40 megapixels is well above any real product photo.
# Checked explicitly from the header before decoding (no process-wide
# warnings juggling, which isn't thread-safe); Pillow's own guard is set to
# the same limit as a backstop.
MAX_SOURCE_PIXELS = 40_000_000
Image.MAX_IMAGE_PIXELS = MAX_SOURCE_PIXELS
_ACCEPTED_FORMATS = {"JPEG", "PNG", "WEBP"}
# Anything Pillow can raise while reading or converting a bad or unusual
# file: all of them mean "we can't use this image", a 400, never a 500.
_IMAGE_ERRORS = (
    UnidentifiedImageError,
    OSError,
    SyntaxError,
    ValueError,
    TypeError,
    struct.error,
    Image.DecompressionBombError,
)
_UNREADABLE = "This image couldn't be read. Try another JPG, PNG or WebP file."


@dataclass(frozen=True)
class ProcessedImage:
    data: bytes
    content_type: str
    extension: str
    width: int
    height: int


class PillowImageProcessor:
    def prepare_product_image(self, data: bytes) -> ProcessedImage:
        try:
            image = Image.open(io.BytesIO(data))  # reads the header only
        except _IMAGE_ERRORS as exc:
            raise ValidationError(_UNREADABLE) from exc
        if image.format not in _ACCEPTED_FORMATS:
            raise ValidationError("Upload a JPG, PNG or WebP image")
        if image.width * image.height > MAX_SOURCE_PIXELS:
            raise ValidationError("Image is too large. Use one under 40 megapixels.")

        try:
            image.load()
            image = ImageOps.exif_transpose(image)
            has_alpha = image.has_transparency_data
            if image.mode.startswith("I") or image.mode == "F":
                # 16/32-bit and float images (e.g. 16-bit grayscale PNGs) can't
                # go straight to RGB: scale them to 8-bit grayscale first, by
                # their own brightest value so they don't come out white.
                image = image.convert("F")
                brightest = image.getextrema()[1] or 1
                scale = 255 / brightest if brightest > 255 else 1
                image = image.point(lambda v: v * scale).convert("L")
            image = image.convert("RGBA" if has_alpha else "RGB")
            image.thumbnail((MAX_EDGE_PX, MAX_EDGE_PX), Image.Resampling.LANCZOS)  # never enlarges

            out = io.BytesIO()
            # No exif/icc passed: the saved file carries no metadata.
            image.save(out, format="WEBP", quality=WEBP_QUALITY, method=6)
        except _IMAGE_ERRORS as exc:
            raise ValidationError(_UNREADABLE) from exc

        return ProcessedImage(
            data=out.getvalue(),
            content_type="image/webp",
            extension="webp",
            width=image.width,
            height=image.height,
        )
