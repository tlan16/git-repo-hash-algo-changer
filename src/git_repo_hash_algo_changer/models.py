"""Base class and types for strict, deeply immutable data models."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Any, Literal, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, JsonValue, PlainSerializer

HashAlgorithm = Literal["sha1", "sha256"]

K = TypeVar("K")
V = TypeVar("V")


class Model(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


# `frozen` only blocks reassignment, so containers need read-only types of their own.
FrozenMap = Annotated[Mapping[K, V], AfterValidator(lambda value: MappingProxyType(dict(value))), PlainSerializer(dict)]
FrozenJson = Annotated[JsonValue, AfterValidator(_freeze), PlainSerializer(_thaw)]
