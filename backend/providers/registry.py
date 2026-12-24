from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import threading
import time

from backend.providers.base import GenerationProvider, ModelInfo, ProviderError, is_simulated_provider
from backend.providers.openai_images import OpenAIImagesProvider
from backend.settings import ProviderConfig


ADAPTERS = {"openai_images": OpenAIImagesProvider}


@dataclass(frozen=True)
class Directory:
    models: dict[str, ModelInfo]
    updated: float
    last_success_at: str | None
    error: str | None


class ProviderRegistry:
    @staticmethod
    def for_version(config: ProviderConfig) -> GenerationProvider:
        if config.adapter not in ADAPTERS:
            raise ProviderError("未安装原服务协议，请核对原任务", uncertain=True)
        return ADAPTERS[config.adapter](config)

    def __init__(self, configs: list[ProviderConfig]):
        self.configs = {config.id: config for config in configs}
        if len(self.configs) != len(configs):
            raise ValueError("服务商 id 重复")
        self.providers: dict[str, GenerationProvider] = {}
        for config in configs:
            if config.adapter not in ADAPTERS:
                raise ValueError(f"未知生成协议 {config.adapter}")
            self.providers[config.id] = ADAPTERS[config.adapter](config)
        self._directories: dict[str, Directory] = {}
        self._locks = {key: threading.Lock() for key in self.providers}

    def _directory(self, key: str, refresh: bool) -> Directory:
        observed = self._directories.get(key)
        with self._locks[key]:
            current = self._directories.get(key)
            # A refresh completed while this caller waited for the same provider.
            if current and (current is not observed or (not refresh and time.monotonic() - current.updated < 120)):
                return current
            success = current.last_success_at if current else None
            try:
                models = {model.id: model for model in self.providers[key].list_models()
                          if model.provider_id == key and model.id.strip() and len(model.id) <= 200
                          and model.combinations and model.modality in ("image", "video")
                          and (model.modality == "image" or (model.durations and model.frame_rates))}
                success = datetime.now(timezone.utc).isoformat()
                error = None
            except ProviderError as exc:
                models, error = {}, str(exc)
            except (OSError, ValueError, ImportError):
                models, error = {}, "服务商凭据或配置读取失败"
            result = Directory(models, time.monotonic(), success, error)
            self._directories[key] = result
            return result

    def catalog(self, refresh: bool = False, provider_id: str | None = None) -> dict:
        providers, models = [], []
        for key, config in self.configs.items():
            if provider_id is not None and key != provider_id:
                continue
            directory = self._directory(key, refresh)
            providers.append({"id": key, "name": config.name, "default_model": config.default_model,
                              "credential_configured": config.credential_configured(),
                              "simulation_only": is_simulated_provider(self.providers[key]),
                              "discover": config.discover,
                              "error": directory.error, "last_success_at": directory.last_success_at})
            models.extend(asdict(self._effective(config, model)) for model in directory.models.values())
        return {"providers": providers, "models": models}

    @staticmethod
    def _effective(config, model):
        return replace(model, terms_status=config.effective_terms(), pricing_status=config.pricing_status)

    def model(self, provider_id: str, model_id: str) -> ModelInfo:
        if provider_id in self.providers:
            model = self._directory(provider_id, False).models.get(model_id)
            if model:
                return self._effective(self.configs[provider_id], model)
        raise ValueError("所选模型未出现在当前服务商的可用目录中，请刷新模型列表")
