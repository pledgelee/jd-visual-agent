from dataclasses import dataclass, field
from itertools import product
from typing import Literal, Protocol

from backend.permissions import MAX_GENERATION_COUNT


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
    max_count: int = MAX_GENERATION_COUNT
    async_supported: bool = False
    declared_capabilities: list[str] = field(default_factory=list)
    verified_combinations: list[dict] = field(default_factory=list)
    combinations: list[dict] = field(default_factory=list)
    durations: list[int] = field(default_factory=list)
    frame_rates: list[int] = field(default_factory=list)
    terms_status: str = "unverified"
    pricing_status: str = "unknown"
    manual: bool = False

    def __post_init__(self):
        if not self.combinations:
            self.combinations = [
                {"operation": op, "size": size, "quality": quality}
                for op, size, quality in product(self.operations, self.sizes, self.qualities)
            ]
        self.combinations = [
            {**row, "max_count": row.get("max_count", self.max_count),
             "reference_required": row["operation"] == "edit"}
            for row in self.combinations
        ]

    def accepts(self, request: dict) -> bool:
        duration, rate = request.get("duration"), request.get("frame_rate")
        if self.modality == "video":
            if (type(duration) is not int or duration not in self.durations or
                    type(rate) is not int or rate not in self.frame_rates):
                return False
        elif duration is not None or rate is not None:
            return False
        return (self.provider_id == request.get("provider_id") and self.id == request.get("model")
                and request.get("operation") in self.operations
                and request.get("size") in self.sizes and request.get("quality") in self.qualities
                and self.modality == request.get("modality")
                and any(all(row[key] == request.get(key) for key in ("operation", "size", "quality"))
                        and row["reference_required"] == bool(request.get("reference_asset_id"))
                        and type(request.get("count")) is int
                        and 1 <= request["count"] <= min(row["max_count"], self.max_count, MAX_GENERATION_COUNT)
                        for row in self.combinations))


@dataclass
class GenerationRequest:
    model: str
    modality: Literal["image", "video"]
    operation: str
    prompt: str
    size: str
    quality: str
    count: int = 1
    duration: int | None = None
    frame_rate: int | None = None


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
