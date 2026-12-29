# 从源码运行 TokenSpeed

使用 Apple 芯片的 Mac 可直接[下载安装包](../README.md)。以下步骤适用于 Intel Mac 用户和开发者。

## 安装与启动

以下步骤已在 macOS 上验证。准备好 [Git](https://git-scm.com/downloads)、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [Node.js 22](https://nodejs.org/)（含 npm）。Python 3.12 由 uv 管理。如果已经安装 Homebrew，可以用下面两行准备环境。

```bash
brew install git uv node@22
export PATH="$(brew --prefix node@22)/bin:$PATH"
```

接着在终端下载源码并启动。

```bash
git clone https://github.com/YxzRainy/TokenSpeed.git
cd TokenSpeed
./start.sh
```

首次启动需要联网下载依赖并构建网页。看到 `TokenSpeed → http://127.0.0.1:8765` 后，打开 [本机控制台](http://127.0.0.1:8765)。使用期间请保持终端运行，按 `Ctrl+C` 停止。下次从项目目录运行 `./start.sh` 即可。

如果端口已占用，运行 `./start.sh --port 8766`，打开 [127.0.0.1:8766](http://127.0.0.1:8766)。

## 更新与开发

使用源码时，停止服务后在项目目录更新、同步前端依赖并重新启动。

```bash
git pull --ff-only
npm --prefix frontend ci
./start.sh
```

后端使用 Python、FastAPI 和 SQLite，前端使用 React、TypeScript 和 Vite。首次开发时可直接运行以下命令完成依赖安装、构建和测试。

```bash
uv sync --locked
npm --prefix frontend ci
npm --prefix frontend run build
npm --prefix frontend test
uv run --locked ruff check src tests
uv run --locked pytest -q
```

开发时分别在两个终端运行 `uv run --locked tokenspeed` 和 `npm --prefix frontend run dev`，打开 Vite 打印的地址。已有前端构建时，只运行第一条即可使用控制台。

## 本机数据和配置

- 控制台只监听本机回环地址。请勿将控制台或管理接口暴露到公网。
- macOS 的默认数据库为 `~/Library/Application Support/TokenSpeed/tokenspeed.sqlite3`。其他系统默认使用 `$XDG_DATA_HOME/tokenspeed` 或 `~/.local/share/tokenspeed`。可用 `./start.sh --data-dir ./.data` 指定目录。
- SQLite 保存渠道配置、测量指标、必要的关联标识和网关 Token 哈希。不会把提示词、模型输出全文、工具参数或原始遥测正文写入测量历史。选择真实上游时，请求内容会发送给所选服务。
- 上游密钥支持当前会话、系统钥匙串或进程环境变量。选择当前会话时，重启服务后需重新填写。程序不会自动加载 `.env`，环境变量名示例见 [配置模板](../.env.example)。

## 相关文档

- [Mac 版构建](macos.md#开发者构建)
- [本地网关和订阅接入](gateway.md)
- [API 测速指标与可选的 GuideLLM 压测](benchmark.md)
- [客户端支持范围与验证方法](verification.md)
- [提交问题](https://github.com/YxzRainy/TokenSpeed/issues) 时请注明系统、客户端版本和复现步骤，先移除密钥、会话标识、私人路径和对话内容。

[返回 TokenSpeed 首页](../README.md)
