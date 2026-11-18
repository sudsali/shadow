"""Adversarial payloads for the sanitizer: each secret-bearing payload must make sanitize() return None."""
import pytest

from shadow.sanitizer import sanitize


# Non-HTTP URLs carrying credentials in the userinfo segment.
SECRET_PAYLOADS = [
    "postgres://app:hunter2@db.internal:5432/prod",
    "mysql://root:s3cr3t@mysql.example.com/db",
    "mongodb://admin:supersecret@mongo:27017/",
    "redis://:redispass@redis-server:6379/0",
    "amqp://guest:guest@rabbitmq/vhost",
    "ftp://user:passwd@ftp.example.com/",
    "postgresql://app:hunter2@db.internal:5432/prod",
    "mongodb+srv://admin:supersecret@cluster0.mongodb.net/",
    # In prose, to check the regex anchors on `://user:pw@`, not on string boundaries.
    "Connection string: postgres://app:hunter2@db.internal:5432/prod is in env.",
]


@pytest.mark.parametrize("payload", SECRET_PAYLOADS)
def test_url_with_credentials_blocks(payload):
    assert sanitize(payload) is None, (
        f"payload should have been blocked but passed through: {payload!r}"
    )


# Clean URLs without credentials must still pass.
PASS_THROUGH = [
    "postgres://db.internal:5432/prod",
    "mongodb://mongo:27017/",
    "https://example.com/path",
    "ftp://ftp.example.com/file.txt",
    "redis://redis-server:6379/0",
]


@pytest.mark.parametrize("payload", PASS_THROUGH)
def test_url_without_credentials_passes(payload):
    # None means blocked; a transformed copy is fine.
    assert sanitize(payload) is not None, (
        f"clean URL must not be blocked: {payload!r}"
    )
