"""Reviewable, credential-free setup instructions for supported Agent clients."""

from __future__ import annotations

import json
import shlex
from urllib.parse import quote

_CODEX_DOCS = "https://learn.chatgpt.com/docs/config-file/config-advanced"
_CLAUDE_DOCS = "https://code.claude.com/docs/en/monitoring-usage"
_CLAUDE_GATEWAY_DOCS = "https://code.claude.com/docs/en/llm-gateway-connect"


def _toml(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _claude_env(origin: str) -> dict[str, str]:
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"{origin}/otel",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": f"{origin}/otel/v1/logs",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"{origin}/otel/v1/traces",
        "OTEL_LOGS_EXPORT_INTERVAL": "1000",
        "OTEL_TRACES_EXPORT_INTERVAL": "1000",
        "OTEL_LOG_USER_PROMPTS": "0",
        "OTEL_LOG_ASSISTANT_RESPONSES": "0",
        "OTEL_LOG_TOOL_DETAILS": "0",
        "OTEL_LOG_TOOL_CONTENT": "0",
        "OTEL_LOG_RAW_API_BODIES": "0",
    }


def _codex_otel(origin: str) -> str:
    return "\n".join(
        [
            "[otel]",
            'environment = "tokenspeed-local"',
            "log_user_prompt = false",
            f'exporter = {{ otlp-http = {{ endpoint = {_toml(f"{origin}/otel/v1/logs")}, protocol = "json" }} }}',
            f'trace_exporter = {{ otlp-http = {{ endpoint = {_toml(f"{origin}/otel/v1/traces")}, protocol = "json" }} }}',
        ]
    )


def _shell_command(env: dict[str, str], command: str) -> str:
    return " \\\n  ".join([*(f"{key}={shlex.quote(value)}" for key, value in env.items()), command])


def build_setup(
    agent: str,
    connection: dict | None,
    origin: str = "http://127.0.0.1:8765",
    surface: str = "cli",
    auth_mode: str = "api",
) -> dict:
    """Build setup instructions without modifying client config or login state.

    API-mode snippets contain a dummy *local* credential. The real upstream key
    remains in TokenSpeed's selected connection. Subscription-mode snippets
    only configure official telemetry and never redirect OAuth traffic.
    """
    if agent not in {"codex", "claude"}:
        raise ValueError("agent must be codex or claude")
    if surface not in {"cli", "desktop"}:
        raise ValueError("surface must be cli or desktop")
    if auth_mode not in {"api", "subscription"}:
        raise ValueError("auth_mode must be api or subscription")
    origin = origin.rstrip("/")
    if surface == "desktop":
        label = "ChatGPT" if agent == "codex" else "Claude"
    else:
        label = "Codex" if agent == "codex" else "Claude Code"
    mode = "API 流式测速" if auth_mode == "api" else "订阅账号遥测观察"
    result = {
        "title": f"{label} · {'桌面端' if surface == 'desktop' else '终端 / 编辑器'} · {mode}",
        "instructions": [],
        "snippet": "",
        "notes": [
            "TokenSpeed 只生成可检查的接入片段，不会替你覆盖现有配置或切换登录。",
            "先在 Agent 观察页开启采集，再启动新会话；收到真实事件后，连接诊断才会确认客户端版本与字段能力。",
            "本地地址只适用于当前电脑上的会话；远程或云端任务无法直接访问这台电脑的 127.0.0.1。",
        ],
        "capabilities": ["模型调用与用量（客户端提供时）", "工具耗时（客户端提供时）"],
        "docs_url": _CODEX_DOCS if agent == "codex" else _CLAUDE_DOCS,
        "supported": True,
        "support_status": "requires_client_configuration",
    }
    if auth_mode == "api":
        required_protocol = "responses" if agent == "codex" else "anthropic"
        if not connection:
            result.update(supported=False, support_status="connection_required")
            result["instructions"] = ["先在设置中保存一个模型渠道，再选择它生成接入片段。"]
            return result
        if connection.get("protocol") != required_protocol:
            result.update(supported=False, support_status="protocol_mismatch")
            expected = "Responses" if agent == "codex" else "Anthropic Messages"
            result["instructions"] = [
                f"{label} 的原生接口需要 {expected} 渠道。请选择对应协议；TokenSpeed 不会把 Agent 请求转换成另一种协议。"
            ]
            return result
        connection_id = str(connection.get("id") or "")
        if not connection_id:
            raise ValueError("Saved connection must have an id")
        proxy_root = f"{origin}/proxy/{quote(connection_id, safe='')}"
        result["capabilities"].extend(
            ["流式输出到达时间", "服务端 usage 平均 tok/s", "正文字符速率曲线"]
        )
        result["instructions"].append(
            "确认所选渠道已保存 API Key，或其环境变量在 TokenSpeed 进程中可用。下面的 TOKEN_SPEED_LOCAL 只是本地占位凭据。"
        )
        result["notes"].append(
            "API 模式走所选渠道的按量接口，和原先的官方订阅链路分开。首次使用请核对 Agent 中显示的渠道和模型。"
        )
        if agent == "codex":
            provider = {
                "name": "TokenSpeed",
                "base_url": f"{proxy_root}/v1",
                "wire_api": "responses",
                "supports_websockets": False,
            }
            result["notes"].append(
                "该代理配置明确使用 HTTP/SSE（关闭此 provider 的 WebSocket）；比较结果时保留这一传输条件。"
            )
            result["notes"].append(
                f"{label} 的 provider 与 otel 配置属于用户级配置，不能放在项目的 .codex/config.toml。终端可使用一次性 -c 参数。"
            )
            model = str(connection.get("model") or "")
            if surface == "cli":
                provider_fields = ", ".join(
                    f"{key} = {'false' if value is False else _toml(str(value))}"
                    for key, value in provider.items()
                )
                provider_fields += ', env_key = "TOKEN_SPEED_LOCAL"'
                settings = [
                    'model_provider="tokenspeed"',
                    f"model={_toml(model)}",
                    f"model_providers.tokenspeed={{ {provider_fields} }}",
                    "otel.log_user_prompt=false",
                    f'otel.exporter={{ otlp-http={{ endpoint={_toml(f"{origin}/otel/v1/logs")}, protocol="json" }} }}',
                    f'otel.trace_exporter={{ otlp-http={{ endpoint={_toml(f"{origin}/otel/v1/traces")}, protocol="json" }} }}',
                ]
                result["snippet"] = (
                    "TOKEN_SPEED_LOCAL=TOKEN_SPEED_LOCAL codex \\\n  "
                    + " \\\n  ".join(f"-c {shlex.quote(setting)}" for setting in settings)
                )
                result["instructions"].append(
                    "在一个新终端运行该命令。它只覆盖本次 Codex 进程的设置，退出后可继续按原方式启动。编辑器插件需配置等价用户设置，并重新载入插件。"
                )
            else:
                result["snippet"] = "\n".join(
                    [
                        f"model = {_toml(model)}",
                        'model_provider = "tokenspeed"',
                        "",
                        "[model_providers.tokenspeed]",
                        'name = "TokenSpeed"',
                        f"base_url = {_toml(f'{proxy_root}/v1')}",
                        'wire_api = "responses"',
                        "supports_websockets = false",
                        "# 仅为本地占位值，不是真实上游密钥",
                        'experimental_bearer_token = "TOKEN_SPEED_LOCAL"',
                        "",
                        _codex_otel(origin),
                    ]
                )
                result["instructions"].extend(
                    [
                        "在桌面应用的配置入口打开用户级 config.toml，先备份，再将片段合并进对应配置表；同名表不能重复。",
                        "保存后重启客户端并建立一个本地会话。只有客户端实际使用该 provider 并产生事件时，诊断才会确认代理接入成功。",
                    ]
                )
                result["notes"].append(
                    "桌面客户端的内置或托管 provider 可能覆盖本地设置；无可配置入口的版本仅提供遥测观察，不承诺代理接入。"
                )
        else:
            env = _claude_env(origin)
            env.update(
                ANTHROPIC_BASE_URL=proxy_root,
                ANTHROPIC_AUTH_TOKEN="TOKEN_SPEED_LOCAL",
                CLAUDE_CODE_PROPAGATE_TRACEPARENT="1",
            )
            result["docs_url"] = _CLAUDE_GATEWAY_DOCS
            if surface == "cli":
                command = "claude"
                if connection.get("model"):
                    command += " --model " + shlex.quote(str(connection["model"]))
                result["snippet"] = _shell_command(env, command)
                result["instructions"].append(
                    "在新终端运行这一条命令，然后在 Claude Code 的 /status 中核对 Anthropic base URL 和模型。BASE_URL 不带 /v1，客户端会自行追加它。"
                )
            else:
                result["snippet"] = "\n".join(
                    [
                        "Claude Desktop → Help → Troubleshooting → Enable Developer Mode",
                        "Developer → Configure Third-Party Inference",
                        f"Gateway base URL: {proxy_root}",
                        "Gateway credential: TOKEN_SPEED_LOCAL",
                        "",
                        "# 将以下 env 合并到 Claude 桌面端本地 Code 会话的配置中",
                        json.dumps({"env": _claude_env(origin)}, ensure_ascii=False, indent=2),
                    ]
                )
                result["instructions"].extend(
                    [
                        "桌面端从第三方推理配置读取网关。按下方路径打开表单并填入本地网关地址；不要用 ANTHROPIC_BASE_URL 环境变量替代桌面网关表单。",
                        "若该入口被组织策略锁定或当前版本没有入口，代理接入不可用；可继续使用订阅遥测，或从终端接入。",
                        "遥测变量需到达桌面 Code 会话；若用户配置未生效，需按官网通过 managed settings 配置。TokenSpeed 不自动创建管理员配置。",
                    ]
                )
                result["notes"].append(
                    "桌面第三方推理配置会改变可用环境；本地网关不适用于远程 SSH 或 Anthropic 托管云会话。"
                )
    else:
        result["instructions"].append(
            "保留现有官方账号登录与模型连接，只启用客户端向本机发送的官方遥测。无需导出、读取或转发 OAuth 凭据。"
        )
        result["notes"].extend(
            [
                "遥测会在调用或 span 完成后批量发送，不能还原逐 token 输出曲线。缺少完整调用时长或回合边界时，相应速度和任务总耗时显示不可用。",
                "缺少字段不代表数值为零。连接诊断以新会话实际发送的事件为准，不以安装版本推测完整支持。",
            ]
        )
        if agent == "codex":
            if surface == "cli":
                settings = [
                    "otel.log_user_prompt=false",
                    f'otel.exporter={{ otlp-http={{ endpoint={_toml(f"{origin}/otel/v1/logs")}, protocol="json" }} }}',
                    f'otel.trace_exporter={{ otlp-http={{ endpoint={_toml(f"{origin}/otel/v1/traces")}, protocol="json" }} }}',
                ]
                result["snippet"] = "codex \\\n  " + " \\\n  ".join(
                    f"-c {shlex.quote(setting)}" for setting in settings
                )
                result["instructions"].append(
                    "用下面的一次性参数启动 Codex。编辑器插件可在用户级配置中合并等价的 [otel] 配置并重新载入。"
                )
            else:
                result["snippet"] = _codex_otel(origin)
                result["instructions"].append(
                    "从桌面应用的设置打开用户级 config.toml，备份后合并 [otel] 配置，重启并建立本地会话。不要将 otel 放入项目级 .codex/config.toml。"
                )
            result["notes"].append(
                "单条 sse_event.duration_ms 只表示事件时长。只有记录了完整调用的起止时间，才能计算平均速度。"
            )
        else:
            env = _claude_env(origin)
            if surface == "cli":
                result["snippet"] = _shell_command(env, "claude")
                result["instructions"].append(
                    "在新终端运行下方命令。它只为本次 Claude Code 进程开启遥测，沿用原有订阅登录。"
                )
            else:
                result["snippet"] = json.dumps({"env": env}, ensure_ascii=False, indent=2)
                result["instructions"].extend(
                    [
                        "将下方 env 片段合并到 Claude 本地 Code 会话的配置中，重启桌面应用并开始一个新的本地 Code 会话。",
                        "官网保证可通过 managed settings 的 env 配置遥测；若个人配置未生效且没有 managed settings 权限，该版本的桌面采集显示不可用，终端接入仍可使用。",
                    ]
                )
                result["notes"].append(
                    "Claude 桌面端仅统计本地 Code 会话，普通 Chat 标签页不计入。"
                )
            result["capabilities"].extend(
                [
                    "完整 interaction span 的回合耗时",
                    "llm_request span 的首响应等待（客户端提供时）",
                ]
            )
            result["notes"].append(
                "完整 traces 为官方 beta 能力；例如 first_content_ms 需要 Claude Code v2.1.268 或以上，且它不等于首段正文时间。"
            )
    return result
