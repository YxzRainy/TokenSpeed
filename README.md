# TokenSpeed

在本机查看 AI 助手**每轮用了多少 token、输出有多快**。想知道一次回复为什么慢，可以展开看每次调用，也可以用相同的提示词对比几个模型的首响应和输出速度。

**[下载 Mac 安装包 · Apple Silicon](https://github.com/YxzRainy/TokenSpeed/releases/download/v0.1.0/TokenSpeed-0.1.0-macOS-arm64.dmg)**　[版本说明与校验文件](https://github.com/YxzRainy/TokenSpeed/releases/tag/v0.1.0)

> [!IMPORTANT]
> **Mac 首次打开** · 本版仅使用临时签名，未经 Apple 公证。
>
> 1. 双击打开 DMG，把 TokenSpeed 拖入「应用程序」。推出磁盘映像，再从「应用程序」双击 TokenSpeed。
> 2. 若提示「无法验证开发者」，请先确认下载来源可信，并[核对 SHA-256](docs/macos.md#首次打开和校验)。
> 3. 核对无误后，前往 **系统设置 → 隐私与安全性**，向下滚动，找到 TokenSpeed，点击 **「仍要打开」** 并按提示确认。
>
> 之后通常可以直接双击打开。若提示应用已损坏或将损坏电脑，**请停止安装**。[Apple 安全说明](https://support.apple.com/zh-cn/102445)

[快速安装](#快速安装) · [本地演示](#本地演示) · [查看对话](#查看对话) · [接入自己的-api](#接入自己的-api) · [常见问题](#常见问题) · [MIT 许可](LICENSE)

![Agent 面板展示最近一轮输出速度、近 10 轮平均、今日用量和逐轮记录](docs/images/agent.png)

图中这轮输出了 **3,680 tokens**，用时 **42.50 秒**，平均 **86.6 tok/s**，比此前 10 轮的均速快 **21.8%**。本文截图使用虚构会话与本机模拟接口，数值只用于说明读法。

## 快速安装

### Mac 安装包

适用于 **Apple 芯片的 Mac，macOS 13 或更高版本**。无需下载源码，也不用安装 Python、Node.js、uv 或 Git。点击屏幕左上角的苹果菜单，选择「关于本机」即可查看芯片和系统版本。

1. [下载 TokenSpeed 0.1.0](https://github.com/YxzRainy/TokenSpeed/releases/download/v0.1.0/TokenSpeed-0.1.0-macOS-arm64.dmg)，双击打开 `.dmg`。
2. 把 **TokenSpeed** 拖到右侧的「应用程序」文件夹，然后推出磁盘映像。
3. 从「应用程序」双击 **TokenSpeed**。控制台会在独立窗口中打开。想先体验功能，可以直接进入「API 测速」→「本地演示」。

> **首次打开时提示「无法验证开发者」？** 确认来源可信并核对 [SHA-256 校验文件](https://github.com/YxzRainy/TokenSpeed/releases/download/v0.1.0/TokenSpeed-0.1.0-macOS-arm64.dmg.sha256) 后，前往 **系统设置 → 隐私与安全性**，找到 TokenSpeed，点击 **「仍要打开」**。若提示应用已损坏或将损坏电脑，请停止安装。

关闭窗口或按 `⌘Q` 会停止本地服务。通过「显示」→「在浏览器中打开」可以查看实际地址。安装包不含可选的 GuideLLM 压测引擎。Intel Mac 可使用下方源码方式。详见 [Mac 版安装与构建指南](docs/macos.md)。

### 从源码运行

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

> 启动后默认检测本机正在运行的受支持客户端，读取可用的用量记录。点击侧栏底部的「暂停全部监听」可以暂停采集。只读历史和运行本地演示都不需要 API Key。

## 本地演示

**没有安装任何 AI 客户端也能试。** 打开顶部「API 测速」，点击「本地演示」。如果已有渠道，在「渠道」下拉菜单里找到它。程序会对三个本机模拟接口各发一次请求，完成后显示结果。演示数据与 Agent 对话分开统计。

下图的三模型对比可以这样复现。

1. 在「渠道」里只勾选「本地模拟 · Chat」。
2. 打开「选择模型」，勾选 `tokenspeed-demo-fast`、`tokenspeed-demo`、`tokenspeed-demo-slow`，点击「完成」。
3. 选择「中文长文本」，在「测试选项」里设为 3 次、并发 3，点击「应用」再「开始测速」。共发送 9 次本机请求。
4. 点击表头按速度或首响应排序。展开「稳定性」查看波动和 P95，展开「请求明细」定位慢请求。

![API 测速结果按速度排列三个模拟模型，并显示首响应与成功请求数](docs/images/benchmark.png)

**首响应**是等到第一个有效正文、推理或工具片段的时间。**输出均速**按输出 token 数除以完整请求耗时计算，包含等待和网络时间。想复测时，在「测速历史」打开原记录，点击「载入参数」。自定义提示词需要重新填写。标准测速结果支持 JSON 和 CSV 导出。

## 查看对话

1. 打开受支持的客户端，正常完成一次对话。已有可读取的记录时，无需专门再发消息。
2. 在「Agent」左侧选择应用。带绿点的应用排在前面，表示已在监听。点击标题旁的状态查看诊断，右上角可以固定一个会话。
3. 展开「最近对话」中的一行，核对响应次数、用量和耗时。在 ChatGPT 页面点击「今日用量」，可以按模型查看输入、缓存和输出。

![今日用量明细按模型列出响应次数、输入、缓存、输出和总量](docs/images/usage.png)

### 哪些记录能看到

| 侧栏应用 | 数据来源和限制 |
| --- | --- |
| ChatGPT、Claude、Kimi | 分别读取本机 Codex、Claude Code、Kimi Work 的记录。普通云端聊天无法据此逐轮测速。 |
| WorkBuddy、Qoder CN、Grok Build | 读取本机日志。Grok Build 还需匹配 Cursor 和 Grok 的调用记录。 |
| OpenCode 2、ZCode、MiniMax Code、DeepSeek Harness | 读取客户端保存在本机的会话、回合或调用记录。 |
| LM Studio、Antigravity | LM Studio 使用客户端报告的生成耗时。Antigravity 缺少可靠计时时只展示已知用量。 |

**近 10 轮平均怎么算？** 从本轮开始前已结束的记录里，找同一应用、模型和计时方式的最近 10 轮，每轮权重相同。ChatGPT 还区分服务档位，WorkBuddy 区分推理档位。比较会跨会话查找，不含本轮。不足 10 轮时显示实际样本数，缺少可靠用量或计时时不会填成零。

不同客户端可提供的字段不同，详见 [Agent 数据来源与计时规则](docs/agents.md)。

## 接入自己的 API

1. 点击右上角齿轮，进入「设置」→「渠道」→「添加渠道」。
2. 输入名称，选择服务商支持的协议。可选 Chat Completions、Responses 或 Anthropic Messages。填写服务商给出的 Base URL 和 API Key，地址里无需重复追加 `/chat/completions` 等请求路径。
3. 点击「获取模型」，或直接输入服务商提供的模型 ID。在「更多选项」中选择密钥保存方式，然后点「保存」。下图中的地址和模型名仅作示例。

<img src="docs/images/channel.png" alt="添加渠道窗口中的协议、API 地址、密钥和模型 ID 输入框" width="560">

回到「API 测速」，选中渠道和模型。第一次建议设为 **1 次、并发 1**，确认能正常返回后再增加次数。

> **真实请求会消耗上游额度。** 普通 API 默认每个目标请求 5 次。测试前核对选中的模型和重复次数。点击「获取模型」只查询模型目录，不会生成内容。

想让其他本机应用复用渠道，可以在「设置」→「网关」创建访问 Token。明文只展示一次。把页面给出的地址、Token 和模型 ID 填入对应客户端，协议须与渠道匹配。详见 [本地网关和订阅接入](docs/gateway.md)。

## 数据与隐私

- 控制台只监听本机回环地址。请勿将控制台或管理接口暴露到公网。
- macOS 的默认数据库为 `~/Library/Application Support/TokenSpeed/tokenspeed.sqlite3`。其他系统默认使用 `$XDG_DATA_HOME/tokenspeed` 或 `~/.local/share/tokenspeed`。可用 `./start.sh --data-dir ./.data` 指定目录。
- SQLite 保存渠道配置、测量指标、必要的关联标识和网关 Token 哈希。不会把提示词、模型输出全文、工具参数或原始遥测正文写入测量历史。选择真实上游时，请求内容会发送给所选服务。
- 上游密钥支持当前会话、系统钥匙串或进程环境变量。选择当前会话时，重启服务后需重新填写。程序不会自动加载 `.env`，环境变量名示例见 [配置模板](.env.example)。

## 常见问题

| 遇到的情况 | 处理方法 |
| --- | --- |
| 端口已占用 | 运行 `./start.sh --port 8766`，打开 [127.0.0.1:8766](http://127.0.0.1:8766)。 |
| 只有历史或没有绿点 | 确认已开启监听、客户端仍在运行且有本机记录。部分客户端关闭后也能点击「读取本机历史」。 |
| 有用量却没有速度 | 先检查这轮是否结束。缺少输出用量或匹配的起止时间时，面板会保留已知指标，或注明最近一次有效速度的时间。 |
| 获取模型失败 | 检查 Base URL、协议与密钥。服务商未提供模型目录时可手填模型 ID。 |
| 只想预先添加演示渠道 | 使用 `./start.sh --demo`。它会添加三个本机模拟渠道，不会为 Agent 生成示例会话。 |

## 更新与开发

使用安装包时，先退出 TokenSpeed，再从 [Releases](https://github.com/YxzRainy/TokenSpeed/releases) 下载新版替换应用。本机数据库与应用分开存放。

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

- [API 测速指标与可选的 GuideLLM 压测](docs/benchmark.md)
- [客户端支持范围与验证方法](docs/verification.md)
- [提交问题](https://github.com/YxzRainy/TokenSpeed/issues) 时请注明系统、客户端版本和复现步骤，先移除密钥、会话标识、私人路径和对话内容。

## 许可证

TokenSpeed 使用 [MIT 许可证](LICENSE)。可选的 [GuideLLM](https://github.com/vllm-project/guidellm) 子模块沿用上游 Apache-2.0 许可证，见 [第三方声明](THIRD_PARTY_NOTICES.md)。
