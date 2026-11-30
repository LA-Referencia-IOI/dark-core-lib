from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from dark_core_lib.metadata import MetadataService, StoredDocument
from dark_core_lib.metadata.storage import FileSystemMetadataStorage


class InMemoryStorage:
    def __init__(self):
        self.documents = {}

    def store_document(self, content: bytes, content_type: str, schema: str | None = None) -> str:
        cid = f"cid-{len(self.documents) + 1}"
        self.documents[cid] = StoredDocument(content=content, content_type=content_type, schema=schema)
        return cid

    def get_document(self, cid: str) -> StoredDocument:
        return self.documents[cid]

    def health_check(self) -> bool:
        return True


def test_store_level1_with_level2_reference_injects_internal_cid():
    storage = InMemoryStorage()
    service = MetadataService(storage)

    level1, level1_cid = service.store_level1_with_level2_reference(
        {
            "title": "My record",
            "authors": ["Ada Lovelace"],
            "year": 2026,
            "original_metadata": {
                "schema": "datacite",
                "media_type": "application/xml",
            },
        },
        "internal-level2-cid",
    )

    assert level1.original_metadata.cid == "internal-level2-cid"
    stored = storage.get_document(level1_cid)
    assert stored.content_type == "application/json"
    assert b'"cid": "internal-level2-cid"' in stored.content


def test_title_is_the_only_required_bibliographic_field():
    service = MetadataService(InMemoryStorage())
    original = {"schema": "xoai", "media_type": "application/xml"}
    _, cid = service.store_level1_with_level2_reference(
        {"title": "My record", "original_metadata": original}, "cid-l2"
    )
    level1 = service.load_level1(cid)
    assert level1.title == "My record"
    assert level1.authors is None
    assert level1.year is None
    assert level1.original_metadata.cid == "cid-l2"

    with pytest.raises(ValidationError, match="authors"):
        service.with_level2_reference({"title": "My record", "authors": [],
                                      "original_metadata": original}, "cid-l2")

    with pytest.raises(ValidationError) as exc:
        service.with_level2_reference({"original_metadata": original}, "cid-l2")
    assert [error["loc"] for error in exc.value.errors()] == [("title",)]


def test_historical_level1_can_be_read_and_repaired_with_the_same_cid(tmp_path):
    # Earlier deposits could have a blank title. Repair must regenerate their original bytes.
    historical = (
        b'{"$schema": "https://dark.la-referencia.info/schemas/ark-metadata/v1", '
        b'"schema_version": "1.0", "ark": "ark:12345/history", "title": "   ", '
        b'"authors": ["Ana D\\u00edaz"], "year": 2019, "publisher": null, '
        b'"resource_type": null, "language": null, "abstract": null, "subjects": null, '
        b'"rights": null, "alternate_identifiers": null, "alternate_urls": null, '
        b'"original_metadata": {"schema": "xoai", "media_type": "application/xml", '
        b'"cid": "historical-l2-cid"}, "created_at": null, "updated_at": null}'
    )
    storage = FileSystemMetadataStorage(str(tmp_path))
    original_cid = storage.store_document(historical, content_type="application/json")
    service = MetadataService(storage)
    level1 = service.load_level1(original_cid)
    assert level1.title == "   "
    assert level1.authors == ["Ana Díaz"]
    assert level1.year == 2019

    _, repaired_cid = service.store_level1_with_level2_reference(level1, "historical-l2-cid")
    assert repaired_cid == original_cid
    assert storage.get_document(repaired_cid).content == historical


def test_load_level2_reads_document_from_level1_reference():
    storage = InMemoryStorage()
    service = MetadataService(storage)

    level2_cid = storage.store_document(
        b"<record><title>Demo</title></record>",
        content_type="application/xml",
        schema="datacite",
    )
    level1_cid = storage.store_document(
        (
            b'{"$schema":"x","schema_version":"1.0","title":"Demo","authors":["A"],'
            b'"year":2026,"original_metadata":{"schema":"datacite","media_type":"application/xml","cid":"'
            + level2_cid.encode("utf-8")
            + b'"}}'
        ),
        content_type="application/octet-stream",
    )

    level1 = service.load_level1(level1_cid)
    level2 = service.load_level2(level1)

    assert level2.content == b"<record><title>Demo</title></record>"
    assert level2.content_type == "application/xml"


def test_filesystem_storage_health_check_accepts_read_only_mode(tmp_path: Path):
    storage = FileSystemMetadataStorage(str(tmp_path), read_only=True)

    assert storage.health_check() is True
