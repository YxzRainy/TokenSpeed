# 客户端支持范围与验证方法

## 如何验证新记录

1. 启动 TokenSpeed 并进入「Agent」。选中要检查的应用，记下最后一轮的时间、响应次数和用量。
2. 在该应用里完成一次简短对话，或等当前任务结束。真实模型请求可能消耗额度。无需把登录凭据交给 TokenSpeed。
3. 回到同一应用的面板，检查新记录的模型、时间和用量。能展开调用时，对照客户端提供的输入、缓存、输出和耗时。只看到进程或绿点，不能证明该轮用量已经写入。
4. 刷新页面，检查同一轮没有重复计入。固定另一个会话再取消固定，确认速度和对话列表同步切换。

## macOS 本机验证

下表反映检查时可用的记录。客户端版本、日志保留范围、任务类型和字段完整度都会影响结果。

| 本次观察结果 | 本机来源 |
| --- | --- |
| 能显示速度，有至少 10 轮可比历史 | ChatGPT、OpenCode 2、ZCode、MiniMax Code |
| 能显示速度，按实际可比轮数取平均 | WorkBuddy、Kimi、DeepSeek Harness、LM Studio |
| 能显示本轮速度，暂时没有同模型、同计时方式的历史 | Qoder CN、Grok Build |
| 有用量，缺少可靠计时，未显示速度 | Claude、Antigravity |

速度对比会先排除当前轮、未结束和无法可靠计时的记录，再按相同的应用、模型、计时方式和适用档位查找。历史不足时显示实际可比轮数。详见 [Agent 观察](agents.md)。

## 可重复的自动化检查

从干净源码目录按 [开发步骤](development.md#更新与开发) 安装、构建和运行测试。标准测试使用模拟事件及本机 HTTP 流，覆盖协议解析、缓存和推理、去重、并发、异常断流、取消、历史恢复、导出和隐私。未安装可选引擎时，GuideLLM 集成用例会跳过。

若需验证可选引擎，先按 [高级压测说明](benchmark.md#guidellm-高级压测) 安装，再单独执行以下命令。它只访问本地模拟接口。

```bash
uv run --locked pytest -q tests/test_live.py::test_installed_guidellm_runs_both_protocols_without_tokenizer
```

[返回 TokenSpeed 首页](../README.md)
