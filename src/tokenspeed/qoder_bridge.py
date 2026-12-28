"""Text-only Qoder CLI bridge using the official client's existing login.

The subprocess produces one completed JSON result, not native token timing.
No authentication files are read and no transcript is retained by TokenSpeed.
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from fastapi import HTTPException

QODER_MODEL = "qoder-default"
QODER_DOCS = "https://docs.qoder.com/cli/run-in-scripts"
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
TIMEOUT_SECONDS = 180
REQUIRED_FLAGS = (
    "--tools",
    "--strict-mcp-config",
    "--setting-sources",
    "--no-session-persistence",
)


def qoder_environment() -> dict[str, str]:
    # Import lazily so the parent subscription router can import this adapter.
    from tokenspeed.subscriptions import cli_environment

    environment = cli_environment()
    environment.pop("CODEX_HOME", None)
    if directory := os.environ.get("QODER_CONFIG_DIR"):
        environment["QODER_CONFIG_DIR"] = directory
    return environment


def qoder_command(executable: str, model: str) -> list[str]:
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model):
        raise HTTPException(422, "Qoder 模型 ID 无效")
    args = [
        executable,
        "-p",
        "--output-format",
        "json",
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--no-session-persistence",
        "--max-turns",
        "1",
        "--system-prompt",
        "Answer only the supplied text conversation. Return only answer text. "
        "Do not use tools, access files, or perform actions.",
    ]
    if model != QODER_MODEL:
        args.extend(("--model", model))
    return args


async def qoder_status() -> dict:
    info = {
        "id": "qoder",
        "name": "Qoder",
        "status": "not_installed",
        "message": "安装 Qoder CLI 并在终端运行 qoder /login 后可连接本机订阅",
        "docs_url": QODER_DOCS,
    }
    environment = qoder_environment()
    executable = shutil.which("qoder", path=environment["PATH"])
    if not executable:
        return info

    def probe():
        kwargs = {
            "capture_output": True,
            "text": True,
            "timeout": 5,
            "env": environment,
        }
        version = subprocess.run([executable, "--version"], **kwargs)
        help_result = subprocess.run([executable, "--help"], **kwargs)
        return version.stdout.strip()[:100], help_result

    try:
        version, help_result = await asyncio.to_thread(probe)
        compatible = help_result.returncode == 0 and all(
            flag in help_result.stdout for flag in REQUIRED_FLAGS
        )
        info.update(
            version=version,
            status="available" if compatible else "unverified",
            message="已找到 Qoder CLI；登录与模型权限需在首次调用时确认，完成后返回纯文本"
            if compatible
            else "Qoder CLI 版本尚未确认支持纯文本桥接所需的隔离参数，请升级后重试",
        )
    except (OSError, TimeoutError, subprocess.TimeoutExpired, UnicodeError):
        info.update(status="unverified", message="无法确认本机 Qoder CLI 状态")
    return info


def parse_qoder_result(raw: bytes) -> tuple[str, dict]:
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError):
        raise HTTPException(502, "Qoder 返回格式无法识别，请检查客户端版本") from None
    if (
        not isinstance(result, dict)
        or result.get("type") != "result"
        or result.get("subtype") != "success"
        or result.get("is_error") is True
        or not isinstance(result.get("result"), str)
    ):
        raise HTTPException(502, "Qoder 调用未成功完成，请检查本机登录、模型权限及剩余额度")
    # Qoder reports snake_case cumulative usage for the completed query. Do not
    # sum modelUsage/assistant snapshots again or turn missing counts into zero.
    usage = result.get("usage")
    measured = {}
    if isinstance(usage, dict):
        for source, target in (
            ("input_tokens", "input_tokens"),
            ("output_tokens", "output_tokens"),
            ("cache_read_input_tokens", "cached_input_tokens"),
        ):
            value = usage.get(source)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                measured[target] = value
    return result["result"], measured


async def _stop_process(process) -> None:
    if process.returncode is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(process.wait(), timeout=3)
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()


async def generate_qoder(prompt: str, model: str = QODER_MODEL) -> tuple[str, dict]:
    environment = qoder_environment()
    executable = shutil.which("qoder", path=environment["PATH"])
    if not executable:
        raise HTTPException(503, "本机未安装 Qoder CLI，请安装并完成 qoder /login")
    if not isinstance(prompt, str) or len(prompt) > 100000:
        raise HTTPException(413, "文本请求超过本地桥接上限")
    args = qoder_command(executable, model)
    with TemporaryDirectory(prefix="tokenspeed-qoder-") as directory:
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=directory,
                env=environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=1024 * 1024,
            )
        except OSError:
            raise HTTPException(503, "无法启动 Qoder CLI，请检查本机安装") from None
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                process.stdin.write(prompt.encode())
                await process.stdin.drain()
                process.stdin.close()
                chunks = bytearray()
                while chunk := await process.stdout.read(65536):
                    if len(chunks) + len(chunk) > MAX_OUTPUT_BYTES:
                        raise HTTPException(502, "Qoder 返回内容超过本地桥接上限")
                    chunks.extend(chunk)
                code = await process.wait()
                if code != 0:
                    raise HTTPException(502, "Qoder 调用失败，请检查本机登录、模型权限及剩余额度")
                return parse_qoder_result(bytes(chunks))
        except TimeoutError:
            raise HTTPException(504, "Qoder 调用超时，请稍后重试") from None
        except (OSError, ValueError):
            raise HTTPException(502, "Qoder 进程连接中断，请稍后重试") from None
        finally:
            await asyncio.shield(_stop_process(process))
