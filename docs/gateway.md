# 本地网关

统一 Base URL 为 <http://127.0.0.1:8765/gateway/v1>。其他软件填写这个地址、TokenSpeed 生成的访问 Token 和页面给出的模型 ID，即可调用对应渠道。每个 Token 绑定一个渠道。网关按该渠道的原生协议转发，不自动转换三种协议。

## API 渠道

1. 在「设置」添加 API 地址、协议、模型和上游 API Key。
2. 打开「设置」→「网关」→「创建 Token」，选择渠道，填写名称和可用模型。模型留空时使用渠道默认模型。
3. 可在「调用限制」中设置每分钟请求数、最大并发和到期时间。
4. 创建后复制 API 地址与 Token。Token 明文只显示这一次，关闭后无法恢复。需要更换时创建新 Token 并停用旧 Token。
5. 将地址、Token 和模型填入你的编辑器、聊天软件或调用程序。展开「接入配置」可复制对应协议的调用示例。

| 渠道协议 | 生成接口 | Token 认证 |
|---|---|---|
| Chat Completions | `/gateway/v1/chat/completions` | `Authorization: Bearer <Token>` |
| Responses | `/gateway/v1/responses` | `Authorization: Bearer <Token>` |
| Anthropic Messages | `/gateway/v1/messages` | `x-api-key: <Token>` |

`GET /gateway/v1/models` 返回当前 Token 开放的模型列表，需要同样的认证。它表示本地允许调用的模型，不保证上游账户拥有这些模型的权限。

## 订阅登录

打开「设置」→「网关」→「订阅接入」，查看本机客户端状态。可连接的来源会显示连接按钮。连接后会新增专用渠道，再为该渠道创建 Token。这里复用官方 CLI 已有登录，TokenSpeed 不读取或导出其登录文件，不替换全局 Codex 配置。

| 来源 | 当前状态 | 使用方式与限制 |
|---|---|---|
| Codex | 本机 Codex CLI `0.154.0` 的 ChatGPT 登录已完成真实生成及完整网关调用验证 | 先在本机终端完成 `codex login`，再点击「连接本机 Codex」。使用页面给出的 `codex-default` 模型别名 |
| Qoder | 已实现 CLI 适配，尚未验证真实订阅调用 | 安装并完成官方 CLI 登录后，页面检查所需参数是否可用。登录与模型权限仍以首次实际调用为准 |
| WorkBuddy | 待核验 | 尚未确认可复用桌面订阅登录。已有兼容 API 地址时可按 API 渠道接入，不代表支持订阅导出 |

Codex 与 Qoder 的 CLI 桥接目前仅提供 Chat Completions 形式的纯文本调用。支持字段为 `messages`、`model`、`stream`、`stream_options` 和 `n=1`。`stream_options` 只接受布尔值 `include_usage`。输出上限、temperature、推理参数、工具、图像及其他未支持字段会返回 422。模型使用对应订阅渠道的固定别名，不在 Token 中额外开放其他模型。

桥接在独立临时目录中关闭工具与相关扩展，等待完整回答后返回 JSON，或将完整回答包装为 SSE 返回。订阅渠道支持标准测速、重复测试、取消、历史对比和导出。订阅请求与网关共用最多两个并发名额。输出上限和 temperature 仅用于同轮的普通 API，GuideLLM 压测不支持本机订阅。

测速按客户端报告的输出 token 数除以完整请求耗时计算均速，计入 CLI 启动、等待和网络开销。用量可能包含客户端内部提示。缺少输出 token 数时只显示耗时，速度留空。订阅记录标记为 `cli_buffered`，不提供首响应、首正文和实时速率曲线。

下面的示例通过纯文本桥接发起一次请求。将 `YOUR_TOKEN` 替换为在本机创建的 Token。

```bash
curl -N http://127.0.0.1:8765/gateway/v1/chat/completions \
  -H 'Authorization: Bearer YOUR_TOKEN' \
  -H 'Content-Type: application/json' \
  -d '{"model":"codex-default","messages":[{"role":"user","content":"请用三句话介绍注意力机制"}],"stream":true}'
```

每次实际调用仍消耗原 API 或订阅账户的额度，创建本地 Token 不增加平台额度。TokenSpeed 记录已收到的请求和已知 token 用量，不将它当作平台剩余余额。

暂停 Agent 观察后，网关仍会记录请求用量。Token 停用阻止新请求，已开始的调用继续返回。断开连接会关闭上游连接并清理本地 CLI 任务。每分钟请求数采用进程内滑动窗口，服务重启后窗口重置。已保存的 Token 哈希与已完成调用累计用量保留。服务仍只监听本机，当前地址用于同一台电脑上的软件。

相关文档见 [Codex 非交互模式](https://learn.chatgpt.com/docs/non-interactive-mode)、[Qoder 脚本调用](https://docs.qoder.com/cli/run-in-scripts)。具体客户端版本能力以页面检测和真实调用为准。

[返回 TokenSpeed 首页](../README.md)
