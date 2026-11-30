"""Two-level metadata schema definitions shared across services."""

from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, field_validator
from dark_core_lib.ark_id import parse_ark_id
from dark_core_lib.exceptions import ARKError


class MetadataSchemaType(str, Enum):
    """Supported original-metadata schema types."""

    DUBLIN_CORE = "dublin_core"
    OAI_DC = "oai_dc"
    DATACITE = "datacite"
    OPENAIRE4 = "openaire4"
    JATS = "jats"
    OTHER = "other"


class AlternateIdentifierL1(BaseModel):
    """Alternate identifier inside Level-1 metadata."""

    schema_: str = Field(..., alias="schema", description="Identifier schema")
    value: str = Field(..., description="Identifier value")

    model_config = {"populate_by_name": True}


class OriginalMetadataRef(BaseModel):
    """Reference to the original Level-2 metadata."""

    schema_: str = Field(..., alias="schema", description="Original metadata schema")
    media_type: str = Field(..., description="Original metadata MIME type")
    cid: Optional[str] = Field(None, description="Internal CID for the original metadata")

    model_config = {"populate_by_name": True}


LEVEL1_SCHEMA_URI = "https://dark.la-referencia.info/schemas/ark-metadata/v1"
LEVEL1_SCHEMA_VERSION = "1.0"


class Level1Metadata(BaseModel):
    """Minimal public metadata persisted as the Level-1 record."""

    schema_uri: str = Field(default=LEVEL1_SCHEMA_URI, alias="$schema")
    schema_version: str = Field(default=LEVEL1_SCHEMA_VERSION)
    ark: Optional[str] = Field(None, description="Full ARK identifier")

    @field_validator("ark")
    @classmethod
    def normalize_ark(cls, value):
        if value is None:
            return None
        try:
            return parse_ark_id(value).compact
        except ARKError as exc:
            raise ValueError(str(exc)) from exc

    title: str = Field(..., description="Resource title")
    authors: Optional[list[str]] = Field(None, min_length=1, description="List of author names")
    year: Optional[int] = Field(None, description="Publication year")

    publisher: Optional[str] = Field(None)
    resource_type: Optional[str] = Field(None)
    language: Optional[str] = Field(None)
    abstract: Optional[str] = Field(None)
    subjects: Optional[list[str]] = Field(None)
    rights: Optional[str] = Field(None)
    alternate_identifiers: Optional[list[AlternateIdentifierL1]] = Field(None)
    alternate_urls: Optional[list[str]] = Field(None)
    original_metadata: OriginalMetadataRef = Field(...)
    created_at: Optional[datetime] = Field(None)
    updated_at: Optional[datetime] = Field(None)

    model_config = {"populate_by_name": True}
