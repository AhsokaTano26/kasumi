"""A per-turn drawing instruction and its in-memory QQ attachment."""

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class Drawing(BaseModel):
    """Only the current turn's numbered attachments can be selected by the model."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, frozen=True)
    prompt: str = Field(min_length=1, max_length=4000, repr=False)
    size: Literal["1024x1024", "1536x1024", "1024x1536"]
    references: list[Annotated[int, Field(ge=1, le=6)]] = Field(max_length=6)

    def select(self, images: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(self.references)) != len(self.references) or any(
            i > len(images) for i in self.references
        ):
            raise ValueError("无效的参考图编号")
        return tuple(images[i - 1] for i in self.references)


@dataclass(frozen=True)
class GeneratedImage:
    data: bytes = field(repr=False)


class ImageUploadError(Exception):
    """The upload failed before a passive QQ reply was attempted."""
