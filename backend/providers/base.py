from dataclasses import dataclass, field
from typing import Literal, Protocol


class ProviderError(Exception):
    """Safe public error. The raw upstream response stays out of the UI and logs."""

    def __init__(self, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = uncertain


@dataclass
class ModelInfo:
    provider_id: str
    id: str
    modality: Literal["image", "video"]
    operations: list[str]
    sizes: list[str]
    qualities: list[str]


@dataclass
class GenerationRequest:
    model: str
    modality: Literal["image", "video"]
    operation: str
    prompt: str
    size: str
    quality: str
    count: int = 1


@dataclass
class ProviderResult:
    status: Literal["succeeded", "pending"]
    remote_id: str | None = None
    outputs: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)


class GenerationProvider(Protocol):
    """All provider-specific fields stop here. Async video uses remote_id + poll."""

    def list_models(self) -> list[ModelInfo]: ...

    def submit(self, request: GenerationRequest, reference: tuple[bytes, str] | None = None) -> ProviderResult: ...

    def poll(self, remote_id: str) -> ProviderResult: ...


def is_simulated_provider(provider: GenerationProvider | None) -> bool:
    """Use adapter code, never request or provider configuration, to identify a local simulation."""
    return getattr(provider, "simulation_only", False) is True
