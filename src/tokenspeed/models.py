"""Validated public inputs. Secrets are handled outside stored documents."""

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator


class ConnectionInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(max_length=2048)
    model: str = Field(min_length=1, max_length=200)
    protocol: Literal["chat_completions", "responses", "anthropic"] = "chat_completions"
    api_key: str | None = Field(default=None, max_length=4096)
    api_key_env: str = Field(default="", max_length=100)
    secret_storage: Literal["session", "keychain"] = "session"
    clear_api_key: bool = False
    max_tokens_parameter: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    send_temperature: bool = True

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        value = value.strip()
        if any(character.isspace() or ord(character) < 32 for character in value):
            raise ValueError("接口地址不能包含空白或控制字符，请对路径中的空格进行 URL 编码")
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("接口地址必须是完整的 HTTP 或 HTTPS URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("接口地址不能包含账号、密钥、查询参数或片段")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("接口地址的端口格式无效") from exc
        return value.rstrip("/")

    @field_validator("name", "model")
    @classmethod
    def nonempty_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("名称和模型 ID 不能为空白")
        return value.strip()

    @field_validator("api_key")
    @classmethod
    def trim_key(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("api_key_env")
    @classmethod
    def validate_env(cls, value: str) -> str:
        if value and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
            raise ValueError("环境变量名格式不正确")
        return value


class ModelDiscoveryInput(BaseModel):
    base_url: str = Field(max_length=2048)
    protocol: Literal["chat_completions", "responses", "anthropic"] = "chat_completions"
    api_key: str | None = Field(default=None, max_length=4096)
    api_key_env: str | None = Field(default=None, max_length=100)
    connection_id: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return ConnectionInput.validate_url(value)

    @field_validator("api_key")
    @classmethod
    def trim_key(cls, value: str | None) -> str | None:
        return ConnectionInput.trim_key(value)

    @field_validator("api_key_env")
    @classmethod
    def validate_env(cls, value: str | None) -> str | None:
        return ConnectionInput.validate_env(value) if value is not None else None


class TestTarget(BaseModel):
    connection_id: str = Field(min_length=1, max_length=200)
    model: str = Field(min_length=1, max_length=200)

    @field_validator("model")
    @classmethod
    def validate_model(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(c) < 32 for c in value):
            raise ValueError("模型 ID 不能为空或包含控制字符")
        return value


class RunInput(BaseModel):
    connection_ids: list[str] = Field(default_factory=list, max_length=20)
    targets: list[TestTarget] = Field(default_factory=list, max_length=20)
    preset: Literal["chinese", "code", "custom"] = "chinese"
    prompt: str | None = Field(default=None, max_length=100000)
    repetitions: int = Field(default=5, ge=1, le=50)
    concurrency: int = Field(default=1, ge=1, le=32)
    max_tokens: int = Field(default=1024, ge=1, le=32768)
    temperature: float = Field(default=0.2, ge=0, le=2)
    timeout_seconds: float = Field(default=120, ge=1, le=1800)
    engine: Literal["native", "guidellm"] = "native"
    duration_seconds: int = Field(default=30, ge=10, le=600)

    @field_validator("connection_ids")
    @classmethod
    def distinct_connections(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def validate_targets(self):
        if bool(self.connection_ids) == bool(self.targets):
            raise ValueError("请选择渠道或模型目标，两种选择不能同时提交")
        self.targets = list(
            {(target.connection_id, target.model): target for target in self.targets}.values()
        )
        return self


class ObservationInput(BaseModel):
    enabled: bool


PRESETS = [
    {
        "id": "chinese",
        "name": "中文长文本",
        "description": "持续输出说明文字，观察长回答的等待与输出稳定性。",
        "prompt": "请用中文详细解释大语言模型的工作原理，从分词、注意力机制、预训练到推理过程。"
        "请连续写作，使用具体例子，尽可能充分展开，每一部分至少两段。不要提前总结。",
    },
    {
        "id": "code",
        "name": "代码生成",
        "description": "连续生成代码，观察编程场景下的输出速度。",
        "prompt": "请用 Python 实现一个完整的 LRU 缓存，包含类型注解、线程安全、TTL、"
        "容量淘汰、统计信息及使用示例。直接输出代码，充分注释关键步骤。",
    },
    {
        "id": "custom",
        "name": "自定义",
        "description": "使用自己的固定提示词进行可重复测试。",
        "prompt": "",
    },
]
