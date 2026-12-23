from dataclasses import asdict
import threading
import time

from backend.providers.base import GenerationProvider, ModelInfo, ProviderError
from backend.providers.openai_images import OpenAIImagesProvider
from backend.settings import ProviderConfig


ADAPTERS = {"openai_images": OpenAIImagesProvider}


class ProviderRegistry:
    def __init__(self, configs: list[ProviderConfig]):
        self.configs = {config.id: config for config in configs}
        self.providers: dict[str, GenerationProvider] = {}
        for config in configs:
            if config.adapter not in ADAPTERS:
                raise ValueError(f"未知生成协议 {config.adapter}")
            self.providers[config.id] = ADAPTERS[config.adapter](config)
        self._catalog: list[ModelInfo] = []
        self._updated = 0.0
        self._errors: dict[str, str] = {}
        self._lock = threading.Lock()

    def catalog(self, refresh: bool = False) -> dict:
        with self._lock:
            if refresh or time.monotonic() - self._updated > 120:
                models = []
                errors = {}
                for provider_id, provider in self.providers.items():
                    try:
                        models.extend(provider.list_models())
                    except ProviderError as error:
                        errors[provider_id] = str(error)
                    except (OSError, ValueError, ImportError):
                        errors[provider_id] = "服务商凭据或配置读取失败"
                self._catalog = models
                self._errors = errors
                self._updated = time.monotonic()
            return {"providers": [{"id": config.id, "name": config.name, "default_model": config.default_model, "error": self._errors.get(config.id)} for config in self.configs.values()], "models": [asdict(model) for model in self._catalog]}

    def model(self, provider_id: str, model_id: str) -> ModelInfo:
        self.catalog()
        for model in self._catalog:
            if model.provider_id == provider_id and model.id == model_id:
                return model
        raise ValueError("所选模型未出现在当前服务商的可用目录中，请刷新模型列表")
