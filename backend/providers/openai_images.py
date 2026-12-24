import json

import httpx

from backend.providers.base import GenerationRequest, ModelInfo, ProviderError, ProviderResult
from backend.settings import ProviderConfig


class OpenAIImagesProvider:
    def __init__(self, config: ProviderConfig):
        self.config = config
        self.base_url = config.base_url.rstrip("/")
        if self.base_url.endswith("/v1"):
            self.base_url = self.base_url[:-3]

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url + "/",
            headers={"Authorization": "Bearer " + self.config.api_key(), "User-Agent": "JDVisualV1/0.1"},
            timeout=httpx.Timeout(self.config.timeout_seconds, connect=15),
            follow_redirects=False,
        )

    def _check(self, response: httpx.Response) -> dict:
        if response.status_code >= 500:
            raise ProviderError("上游服务异常，请核对供应商使用记录后决定是否新建任务", uncertain=True)
        errors = {400: "上游拒绝请求，请核对模型参数", 401: "服务商密钥无效", 402: "服务商额度不足", 403: "密钥无该模型权限", 404: "服务商接口或模型不存在", 429: "服务商限流或额度不足"}
        if response.status_code != 200:
            raise ProviderError(errors.get(response.status_code, "服务商返回非成功状态"))
        try:
            result = response.json()
        except (json.JSONDecodeError, UnicodeError) as error:
            raise ProviderError("上游响应格式异常，请核对供应商记录", uncertain=True) from error
        if not isinstance(result, dict):
            raise ProviderError("上游响应结构异常", uncertain=True)
        return result

    def list_models(self) -> list[ModelInfo]:
        available = []
        declarations: dict[str, list[str]] = {}
        if self.config.discover:
            try:
                with self._client() as client:
                    response = client.get("/v1/models", timeout=min(20, self.config.timeout_seconds))
                data = self._check(response)
            except httpx.HTTPError as error:
                raise ProviderError("模型目录连接失败，请稍后刷新") from error
            rows = data.get("data")
            if not isinstance(rows, list):
                raise ProviderError("模型目录格式异常")
            for model in rows:
                if not isinstance(model, dict):
                    continue
                model_id = model.get("id")
                endpoints = model.get("supported_endpoint_types") or []
                if not isinstance(model_id, str) or not model_id.strip() or len(model_id) > 200:
                    continue
                if isinstance(endpoints, list) and ("image-generation" in endpoints or (
                    not endpoints and model_id in self.config.models
                )):
                    available.append(model_id)
                    declarations[model_id] = [item for item in endpoints if item in ("image-generation", "image-edit")]
        else:
            if not self.config.api_key().strip():
                raise ProviderError("请先配置服务商密钥")
            available = [name for name in self.config.models
                         if self.config.model_options.get(name, {}).get("manual_authorized") is True]
        models = []
        for name in sorted(set(available)):
            overrides = self.config.model_options.get(name, {})
            models.append(ModelInfo(
                self.config.id, name, "image",
                list(overrides.get("operations", self.config.operations)),
                list(overrides.get("sizes", self.config.sizes)),
                list(overrides.get("qualities", self.config.qualities)),
                max_count=overrides.get("max_count", self.config.max_count),
                declared_capabilities=declarations.get(name, []),
                combinations=overrides.get("combinations", []),
                verified_combinations=overrides.get("verified_combinations", []),
                manual=not self.config.discover,
            ))
        return models

    def submit(self, request: GenerationRequest, reference: tuple[bytes, str] | None = None) -> ProviderResult:
        payload = {"model": request.model, "prompt": request.prompt, "n": request.count, "size": request.size, "quality": request.quality, "response_format": "b64_json"}
        try:
            with self._client() as client:
                if request.operation == "edit":
                    if reference is None:
                        raise ProviderError("图片编辑需要一张参考图")
                    content, mime = reference
                    extension = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}[mime]
                    response = client.post("/v1/images/edits", data={key: str(value) for key, value in payload.items()}, files={"image": ("reference." + extension, content, mime)})
                else:
                    response = client.post("/v1/images/generations", json=payload)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as error:
            raise ProviderError("请求中断或超时，结果暂不确定。请核对供应商使用记录，本任务不会自动重新扣费提交", uncertain=True) from error
        except httpx.HTTPError as error:
            raise ProviderError("生成接口连接失败，请核对供应商使用记录", uncertain=True) from error
        data = self._check(response)
        outputs = []
        rows = data.get("data", [])
        if not isinstance(rows, list):
            raise ProviderError("生成响应结构异常，请核对供应商记录", uncertain=True)
        for item in rows:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("b64_json"), str):
                outputs.append({"b64_json": item["b64_json"]})
            elif isinstance(item.get("url"), str):
                outputs.append({"url": item["url"]})
        if not outputs:
            raise ProviderError("服务商未返回图片，请核对供应商使用记录", uncertain=True)
        usage = data.get("usage", {})
        return ProviderResult("succeeded", remote_id=str(data.get("id") or response.headers.get("x-request-id") or "") or None, outputs=outputs, usage=usage if isinstance(usage, dict) else {})

    def poll(self, remote_id: str) -> ProviderResult:
        raise ProviderError("当前图片协议使用同步返回，无上游轮询接口")
