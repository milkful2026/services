"""Product image storage in S3.

Images are written here by the catalog service only (the admin portal
uploads through `PUT /admin/products/{id}/image`, never straight to S3) and
read by anyone through the public base URL: CloudFront in production, the
bucket's own URL in local dev (see infra/catalog/catalog_stack.py and
local-dev/bootstrap.py). Keys are never reused: each upload gets a new one,
so a cached old image can't be served for a new upload.
"""

from __future__ import annotations

import logging

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from domain.exceptions import ServiceUnavailableError

logger = logging.getLogger(__name__)

# Uploaded image keys never change, so browsers and CDNs may cache them
# for a long time.
_CACHE_CONTROL = "public, max-age=31536000, immutable"


class S3ImageStorage:
    def __init__(self, bucket: str, region_name: str) -> None:
        self._bucket = bucket
        # AWS_ENDPOINT_URL (local dev -> moto) is read by botocore natively.
        # Path-style addressing: a custom endpoint like http://moto:5000
        # can't serve <bucket>.moto virtual-host names; real S3 accepts both.
        self._s3 = boto3.client(
            "s3", region_name=region_name, config=Config(s3={"addressing_style": "path"})
        )

    def put(self, key: str, data: bytes, content_type: str) -> None:
        try:
            self._s3.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
                CacheControl=_CACHE_CONTROL,
            )
        except (BotoCoreError, ClientError) as exc:
            logger.error("image_storage.put failed", extra={"key": key, "error": str(exc)})
            raise ServiceUnavailableError("Couldn't store the image. Please try again.") from exc

    def delete_quietly(self, key: str) -> None:
        try:
            self._s3.delete_object(Bucket=self._bucket, Key=key)
        except (BotoCoreError, ClientError) as exc:
            # Leaves an unused file behind; never fails the upload itself.
            logger.warning("image_storage.delete failed", extra={"key": key, "error": str(exc)})
