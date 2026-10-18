from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator


ACTIONS = frozenset({"project:read", "task:submit_read", "task:read"})


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClientCreate(StrictInput):
    request_key: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    name: str = Field(min_length=1, max_length=120)
    redirect_uris: list[str] = Field(min_length=1, max_length=10)
    allowed_actions: list[Literal["project:read", "task:submit_read", "task:read"]] = Field(default_factory=lambda: ["project:read"])

    @field_validator("redirect_uris")
    @classmethod
    def validate_redirects(cls, values):
        for value in values:
            parsed = urlsplit(value)
            if (len(value) > 2048 or parsed.fragment or parsed.username or parsed.password
                or not parsed.hostname or "\r" in value or "\n" in value
                or not (parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}))):
                raise ValueError("Redirect URI must be an exact HTTPS URL or loopback callback")
        return sorted(set(values))


class ConsentInput(StrictInput):
    request_id: str = Field(min_length=1, max_length=64)
    allow: bool
    projects: dict[str, list[Literal["project:read", "task:submit_read", "task:read"]]] = Field(default_factory=dict, max_length=50)


class ListProjectsInput(StrictInput):
    pass


class SubmitTaskInput(StrictInput):
    project_id: str = Field(min_length=1, max_length=64)
    request_key: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    title: str = Field(min_length=1, max_length=240)
    brief: str = Field(min_length=1, max_length=20000)
    success_criteria: list[str] = Field(min_length=1, max_length=16)
    authority_preset: Literal["read_only"] = "read_only"

    @field_validator("success_criteria")
    @classmethod
    def bounded_criteria(cls, values):
        if any(not value.strip() or len(value.encode("utf-8")) > 4096 for value in values) or sum(len(v.encode("utf-8")) for v in values) > 8000:
            raise ValueError("Acceptance criteria are too large or empty")
        return values


class GetOperationInput(StrictInput):
    operation_id: str = Field(min_length=1, max_length=64)
