import AppKit
import WebKit

// One local service per window. The launcher accepts the port only from its own child.
@main
final class Launcher: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKDownloadDelegate {
    private let service = Process()
    private let lifetime = Pipe()
    private let output = Pipe()
    private let web = WKWebView(frame: .zero)
    private let status = NSTextField(labelWithString: "正在启动 TokenSpeed…")
    private var mainWindow: NSWindow!
    private var origin: URL?
    private var stopping = false
    private var failed = false

    static func main() {
        let app = NSApplication.shared
        let delegate = Launcher()
        app.setActivationPolicy(.regular)
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        makeMenu()
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1240, height: 790),
            styleMask: [.titled, .resizable, .closable, .miniaturizable],
            backing: .buffered, defer: false
        )
        mainWindow = window
        window.title = "TokenSpeed"
        window.minSize = NSSize(width: 700, height: 490)
        window.isReleasedWhenClosed = false
        window.center()
        window.setFrameAutosaveName("TokenSpeed Main")
        let content = window.contentView!
        web.navigationDelegate = self
        web.isHidden = true
        web.frame = content.bounds
        web.autoresizingMask = [.width, .height]
        content.addSubview(web)
        status.translatesAutoresizingMaskIntoConstraints = false
        status.textColor = .secondaryLabelColor
        content.addSubview(status)
        NSLayoutConstraint.activate([
            status.centerXAnchor.constraint(equalTo: content.centerXAnchor),
            status.centerYAnchor.constraint(equalTo: content.centerYAnchor)
        ])
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        startService()
    }

    private func makeMenu() {
        let bar = NSMenu()
        func menu(_ title: String) -> NSMenu {
            let item = NSMenuItem()
            item.submenu = NSMenu(title: title)
            bar.addItem(item)
            return item.submenu!
        }
        let appMenu = menu("TokenSpeed")
        appMenu.addItem(withTitle: "关于 TokenSpeed", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏 TokenSpeed", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(withTitle: "退出 TokenSpeed", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let edit = menu("编辑")
        for (title, action, key) in [
            ("撤销", "undo:", "z"), ("剪切", "cut:", "x"), ("拷贝", "copy:", "c"),
            ("粘贴", "paste:", "v"), ("全选", "selectAll:", "a")
        ] {
            edit.addItem(withTitle: title, action: Selector(action), keyEquivalent: key)
        }
        let view = menu("显示")
        view.addItem(withTitle: "刷新", action: #selector(refresh), keyEquivalent: "r").target = self
        view.addItem(withTitle: "在浏览器中打开", action: #selector(openBrowser), keyEquivalent: "b").target = self
        let window = menu("窗口")
        window.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        window.addItem(withTitle: "关闭并退出", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        NSApp.windowsMenu = window
        NSApp.mainMenu = bar
    }

    @objc private func refresh() {
        if let url = web.url ?? origin { web.load(URLRequest(url: url)) }
    }

    @objc private func openBrowser() {
        if let url = web.url ?? origin, isLocal(url) { NSWorkspace.shared.open(url) }
    }

    private func startService() {
        service.executableURL = Bundle.main.bundleURL.appendingPathComponent("Contents/MacOS/TokenSpeedService")
        service.currentDirectoryURL = Bundle.main.resourceURL
        service.standardInput = lifetime
        service.standardOutput = output
        service.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async {
                self?.fail("本机服务已停止。请检查磁盘空间和本机数据目录的访问权限，然后重新打开 TokenSpeed。")
            }
        }
        do { try service.run() }
        catch {
            fail("无法启动内置服务。请重新安装完整的 TokenSpeed.app。")
            return
        }
        let reader = output.fileHandleForReading
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            var buffer = Data()
            while buffer.count < 128 {
                let chunk = reader.availableData
                if chunk.isEmpty { break }
                buffer.append(chunk)
                if buffer.contains(10) { break }
            }
            guard let line = String(data: buffer, encoding: .utf8)?.split(separator: "\n").first,
                  line.hasPrefix("READY "), let port = UInt16(line.dropFirst(6)), port > 0,
                  let url = URL(string: "http://127.0.0.1:\(port)/") else { return }
            DispatchQueue.main.async {
                guard let self, !self.stopping, !self.failed else { return }
                self.origin = url
                self.web.load(URLRequest(url: url))
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 60) { [weak self] in
            guard let self, self.web.isHidden else { return }
            self.fail("启动超时。请确认本机有足够可用空间，然后重试。")
        }
    }

    private func fail(_ detail: String) {
        guard !stopping && !failed else { return }
        failed = true
        let alert = NSAlert()
        alert.messageText = "TokenSpeed 无法继续运行"
        alert.informativeText = detail
        alert.addButton(withTitle: "退出")
        alert.runModal()
        NSApp.terminate(nil)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ notification: Notification) {
        stopping = true
        web.stopLoading()
        try? lifetime.fileHandleForWriting.close()
    }

    private func isLocal(_ url: URL) -> Bool {
        guard let origin else { return false }
        return url.scheme == origin.scheme && url.host == origin.host && url.port == origin.port
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { decisionHandler(.cancel); return }
        if isLocal(url) {
            let export = url.path.hasPrefix("/api/runs/") && url.lastPathComponent == "export"
            decisionHandler(action.shouldPerformDownload || export ? .download : .allow)
            return
        }
        if action.navigationType == .linkActivated && url.scheme == "https" {
            NSWorkspace.shared.open(url)
        }
        decisionHandler(.cancel)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction,
                 didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        guard let url = response.url, isLocal(url) else { completionHandler(nil); return }
        let panel = NSSavePanel()
        panel.nameFieldStringValue = suggestedFilename
        panel.beginSheetModal(for: mainWindow) { result in
            completionHandler(result == .OK ? panel.url : nil)
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        guard (error as NSError).code != NSURLErrorCancelled else { return }
        NSAlert(error: error).beginSheetModal(for: mainWindow)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard let url = webView.url, isLocal(url) else { return }
        webView.isHidden = false
        status.isHidden = true
        mainWindow.makeFirstResponder(webView)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) {
        if (error as NSError).code != NSURLErrorCancelled && webView.isHidden {
            fail("未能加载本机控制台。请重新打开 TokenSpeed。")
        }
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        webView.reload()
    }
}
