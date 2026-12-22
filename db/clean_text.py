"""Text Postgres can store. It refuses NUL characters, and half of an emoji (a lone surrogate)
can't be encoded at all. PDFs, model answers and requests can all contain both."""

import re

from pydantic import BaseModel, model_validator

_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def storable(value):
    """The same value with those characters removed, inside lists and dicts too."""
    if isinstance(value, str):
        return _UNSTORABLE.sub("", value)
    if isinstance(value, list):
        return [storable(v) for v in value]
    if isinstance(value, dict):
        return {storable(k): storable(v) for k, v in value.items()}
    return value


def text_or(value, default: str | None = "") -> str | None:
    """A model's answer for a text field, or the default when it sent something else."""
    return value.strip() or default if isinstance(value, str) else default


class Body(BaseModel):
    """A request body whose text can be stored."""

    @model_validator(mode="before")
    @classmethod
    def _storable(cls, data):
        return storable(data)
