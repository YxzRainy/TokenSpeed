# TokenSpeed for Mac

[下载安装包](https://github.com/YxzRainy/TokenSpeed/releases/download/v0.1.0/TokenSpeed-0.1.0-macOS-arm64.dmg) · [查看校验文件和更新记录](https://github.com/YxzRainy/TokenSpeed/releases/tag/v0.1.0)

## 安装

在苹果菜单的「关于本机」中确认芯片与系统。此版本面向 Apple 芯片（arm64），构建目标为 macOS 13 及以上。实际验证设备运行 macOS 26.5.1。Intel 用户可以[从源码运行](../README.md#从源码运行)。

1. 双击 `TokenSpeed-0.1.0-macOS-arm64.dmg`，将 TokenSpeed 拖到右侧的「应用程序」文件夹。
2. 推出磁盘映像，从「应用程序」打开 TokenSpeed。应用会启动一个只绑定到本机的服务，用系统 WebKit 在独立窗口中加载界面。无需另外安装浏览器或开发环境。
3. 想用现有的 ChatGPT 订阅测速，请看[订阅测速步骤](../README.md#怎么用订阅测速)。不用申请 API Key。主动测速会消耗订阅额度，只看已有记录不会。

## 首次打开和校验

此版本使用 ad-hoc 临时签名，未通过 Apple Developer ID 签名和公证。macOS 可能无法验证开发者。请从本项目的 GitHub Releases 下载。校验文件可以检查下载内容是否一致，不能代替 Apple 开发者身份验证。

可选的校验步骤是把同一版本的 `.dmg` 和 `.dmg.sha256` 文件都放入「下载」文件夹，然后执行以下命令。看到 `OK` 表示文件摘要匹配。

```bash
cd ~/Downloads
shasum -a 256 -c TokenSpeed-0.1.0-macOS-arm64.dmg.sha256
```

如系统提示无法验证开发者，只有确认来源、完整性并接受风险后，才考虑在尝试打开后前往「系统设置」→「隐私与安全性」查看「仍要打开」选项。若摘要不符、提示软件已损坏或会危害电脑，请停止安装。不要关闭系统安全保护。详见 [Apple 的安全打开说明](https://support.apple.com/zh-cn/102445)。

## 使用、退出和更新

- 默认读取受支持客户端保存在本机的记录。点击侧栏的「暂停全部监听」可停止自动采集。参阅 [各客户端提供的字段和限制](agents.md)。
- `⌘R` 刷新页面，`⌘B` 在默认浏览器打开当前面板。默认地址为 `http://127.0.0.1:8765`。如果此端口被占用，程序自动使用其他本机端口。设置网关或外部遥测时，以本次启动的实际地址为准。
- 关闭窗口或按 `⌘Q` 即退出应用并停止服务。仅关闭浏览器标签不会退出应用。
- 本机数据默认保存在 `~/Library/Application Support/TokenSpeed/`，与源码版共用。更新前先退出旧版本，建议备份此目录，再将新应用拖入「应用程序」替换。请避免同时启动多个版本操作同一份数据库。
- 不含第三方 AI 客户端、模型或 GuideLLM。查看某个客户端的用量需要该客户端提供本机记录。使用订阅接入时仍需要相应的官方 CLI 和有效登录。

## 开发者构建

日常使用无需执行以下步骤。在 Apple Silicon Mac 上安装 Xcode Command Line Tools、Git、uv、Node.js 22（带 npm）。在仓库根目录执行以下命令。

```bash
./scripts/build-macos.sh
```

脚本在独立目录安装 Python 和构建工具，重建前端，封装本地服务，编译 Swift 窗口，写入图标和第三方许可，执行临时签名与完整性检查。打包验证会使用临时用户目录访问本机模拟接口，并在默认端口被占用时重复运行。输出保存在 `artifacts/mac-build.*/` 下，包含 DMG 和 SHA-256 校验文件。该脚本不发布版本，也不会使用 Apple 开发者凭据。

[返回项目首页](../README.md)
