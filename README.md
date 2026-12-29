# TokenSpeed

在 Mac 上用现有的 ChatGPT 订阅测速，**不用申请 API Key**。还能查看 Codex、Claude Code 等客户端每轮对话用了多少 Token。

**[下载 Mac 版 · 约 19 MB](https://github.com/YxzRainy/TokenSpeed/releases/download/v0.1.0/TokenSpeed-0.1.0-macOS-arm64.dmg)**　适用于 Apple 芯片的 Mac，需 macOS 13 或更高版本。

> [!IMPORTANT]
> **首次打开**　双击安装包，把 TokenSpeed 拖进「应用程序」，再从那里打开。
>
> 本版未经 Apple 公证。若提示「无法验证开发者」，请先确认来源可信并[校验安装包](https://yxzrainy.github.io/TokenSpeed/#install)。核对无误后，打开 **系统设置 → 隐私与安全性**，找到 TokenSpeed，点击 **「仍要打开」**。
>
> 若校验不符，或系统提示应用已损坏或会损害电脑，请停止安装。[Apple 说明](https://support.apple.com/zh-cn/102445)

## 怎么用订阅测速

1. 在 Mac 上用 ChatGPT 账号登录 [Codex CLI（命令行版）](https://learn.chatgpt.com/docs/codex/cli)。已经登录就跳过这步。
2. 打开 TokenSpeed，在「Agent」里选「ChatGPT」。
3. 点右上角的「…」，选择「单次订阅测速」→「开始测速」。

每测一次都会消耗订阅额度。只看「最近对话」里的速度和用量，不会额外消耗额度。

<img src="docs/images/subscription.png" width="600" alt="ChatGPT 订阅测速示例，显示平均速度、耗时和输出量">

图中是演示数据，平均每秒输出 75.2 个 Token，耗时包含启动和等待。

## 数据与隐私

TokenSpeed 默认读取[支持的客户端](docs/agents.md)留在 Mac 上的记录。测速历史只存在本机，不含对话全文。主动测速时，Codex CLI 会向 OpenAI 发送一段预设的测试内容。

## 从源码运行

使用 Intel Mac 或想自己编译？请看[源码运行与开发指南](docs/development.md)。

[官网](https://yxzrainy.github.io/TokenSpeed/) · [Mac 使用指南](docs/macos.md) · [版本记录](https://github.com/YxzRainy/TokenSpeed/releases) · [反馈问题](https://github.com/YxzRainy/TokenSpeed/issues) · [MIT 许可证](LICENSE) · [第三方声明](THIRD_PARTY_NOTICES.md)
