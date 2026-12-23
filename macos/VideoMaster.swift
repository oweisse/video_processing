import Cocoa
import Darwin
import WebKit

private let kAppName = "Video Master"
private let kDefaultPort = 8787
private let kWindowAutosaveName = "VideoMasterMainWindow"

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate,
    WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate
{
    private var window: NSWindow!
    private var webView: WKWebView!
    private var serverProcess: Process?
    private var ownsServer = false
    private var serverPort: Int = kDefaultPort
    private var isShuttingDown = false
    private var isServerReady = false
    private var activeDownloads: [ObjectIdentifier: WKDownload] = [:]

    private lazy var logFileURL: URL = {
        let dir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent("VideoMaster.log")
    }()

    private lazy var projectURL: URL = {
        if let configured = Bundle.main.object(forInfoDictionaryKey: "ProjectPath") as? String,
           !configured.isEmpty
        {
            return URL(fileURLWithPath: configured, isDirectory: true)
        }
        return URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
    }()

    private var libraryURL: URL {
        // Read the user's last opened output_dir from Video Master's GUI settings if present.
        let settingsURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/video-audio-cleaner/gui.json")
        if let data = try? Data(contentsOf: settingsURL),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let lastDir = obj["last_output_dir"] as? String, !lastDir.isEmpty
        {
            return URL(fileURLWithPath: (lastDir as NSString).expandingTildeInPath, isDirectory: true)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Documents/video_processing_output", isDirectory: true)
    }

    private var appURL: URL {
        URL(string: "http://127.0.0.1:\(serverPort)/")!
    }

    // MARK: - App Lifecycle

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let envPort = ProcessInfo.processInfo.environment["VAC_PORT"],
           let parsed = Int(envPort), (1024...65535).contains(parsed)
        {
            serverPort = parsed
        } else if let plistPort = Bundle.main.object(forInfoDictionaryKey: "ServerPort") as? Int,
                  (1024...65535).contains(plistPort)
        {
            serverPort = plistPort
        }

        setupMainMenu()
        setupWindow()
        showSplash(message: "Starting Video Master local engine…")
        startOrAttachServer()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            window.makeKeyAndOrderFront(nil)
        }
        NSApp.activate(ignoringOtherApps: true)
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        // Keep running in the Dock so active audio cleaning / video revamp / face anchoring jobs continue.
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard ownsServer, let proc = serverProcess, proc.isRunning else {
            return .terminateNow
        }

        let activeJobs = countActiveJobs(port: serverPort)
        if activeJobs > 0 {
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = activeJobs == 1
                ? "1 restoration job is still active"
                : "\(activeJobs) restoration jobs are still active"
            alert.informativeText =
                "Quitting \(kAppName) will stop the local server and interrupt running jobs (saved checkpoints will remain resumable)."
            alert.addButton(withTitle: "Keep Running")
            alert.addButton(withTitle: "Quit Anyway")
            if alert.runModal() == .alertFirstButtonReturn {
                return .terminateCancel
            }
        }

        stopManagedServer()
        return .terminateNow
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopManagedServer()
    }

    // MARK: - Window & Menus

    private func setupWindow() {
        let visibleFrame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 920)
        let width = min(1480.0, visibleFrame.width * 0.94)
        let height = min(940.0, visibleFrame.height * 0.92)
        let rect = NSRect(x: 0, y: 0, width: width, height: height)

        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = kAppName
        window.minSize = NSSize(width: 1120, height: 680)
        window.isReleasedWhenClosed = false
        window.collectionBehavior = [.fullScreenPrimary]
        window.delegate = self
        window.backgroundColor = NSColor(calibratedRed: 0.110, green: 0.110, blue: 0.122, alpha: 1.0)

        window.center()
        window.setFrameAutosaveName(kWindowAutosaveName)

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        config.mediaTypesRequiringUserActionForPlayback = []
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")

        webView = WKWebView(frame: window.contentView!.bounds, configuration: config)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.setValue(false, forKey: "drawsBackground")
        if #available(macOS 13.3, *) {
            webView.isInspectable = true
        }

        window.contentView?.addSubview(webView)
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func setupMainMenu() {
        let mainMenu = NSMenu()

        // App menu
        let appItem = NSMenuItem()
        let appMenu = NSMenu(title: kAppName)
        appMenu.addItem(withTitle: "About \(kAppName)", action: #selector(showAbout(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Hide \(kAppName)", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let hideOthers = appMenu.addItem(
            withTitle: "Hide Others",
            action: #selector(NSApplication.hideOtherApplications(_:)),
            keyEquivalent: "h"
        )
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(withTitle: "Show All", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit \(kAppName)", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        // File menu
        let fileItem = NSMenuItem()
        let fileMenu = NSMenu(title: "File")
        let openLib = fileMenu.addItem(
            withTitle: "Show Library Folder in Finder",
            action: #selector(showLibraryInFinder(_:)),
            keyEquivalent: "l"
        )
        openLib.keyEquivalentModifierMask = [.command, .shift]
        let openScenes = fileMenu.addItem(
            withTitle: "Show Exported Scenes in Finder",
            action: #selector(showScenesInFinder(_:)),
            keyEquivalent: "e"
        )
        openScenes.keyEquivalentModifierMask = [.command, .shift]
        let openBrowser = fileMenu.addItem(
            withTitle: "Open in Default Browser",
            action: #selector(openInBrowser(_:)),
            keyEquivalent: "o"
        )
        openBrowser.keyEquivalentModifierMask = [.command, .option]
        fileMenu.addItem(withTitle: "View Server Log", action: #selector(openServerLog(_:)), keyEquivalent: "")
        fileMenu.addItem(.separator())
        fileMenu.addItem(withTitle: "Close Window", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        fileItem.submenu = fileMenu
        mainMenu.addItem(fileItem)

        // Edit menu (essential for Cmd+C / Cmd+V / Cmd+Z in text fields & subtitle boxes inside WKWebView)
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redoItem = editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "z")
        redoItem.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)

        // View menu
        let viewItem = NSMenuItem()
        let viewMenu = NSMenu(title: "View")
        viewMenu.addItem(withTitle: "Reload", action: #selector(reloadPage(_:)), keyEquivalent: "r")
        viewMenu.addItem(.separator())
        viewMenu.addItem(withTitle: "Actual Size", action: #selector(zoomReset(_:)), keyEquivalent: "0")
        viewMenu.addItem(withTitle: "Zoom In", action: #selector(zoomIn(_:)), keyEquivalent: "+")
        viewMenu.addItem(withTitle: "Zoom Out", action: #selector(zoomOut(_:)), keyEquivalent: "-")
        viewMenu.addItem(.separator())
        let fullScreen = viewMenu.addItem(
            withTitle: "Toggle Full Screen",
            action: #selector(NSWindow.toggleFullScreen(_:)),
            keyEquivalent: "f"
        )
        fullScreen.keyEquivalentModifierMask = [.command, .control]
        viewItem.submenu = viewMenu
        mainMenu.addItem(viewItem)

        // Window menu
        let winItem = NSMenuItem()
        let winMenu = NSMenu(title: "Window")
        winMenu.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "Zoom", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
        winMenu.addItem(.separator())
        winMenu.addItem(withTitle: "Bring All to Front", action: #selector(NSApplication.arrangeInFront(_:)), keyEquivalent: "")
        winItem.submenu = winMenu
        mainMenu.addItem(winItem)

        NSApp.mainMenu = mainMenu
        NSApp.windowsMenu = winMenu
    }

    // MARK: - Menu Actions

    @objc private func showAbout(_ sender: Any?) {
        let mode = ownsServer ? "Managed local server on port \(serverPort)" : "Connected to existing server on port \(serverPort)"
        let alert = NSAlert()
        alert.messageText = kAppName
        alert.informativeText = """
        Local-first VHS video restoration, voice cleaning, photo-anchored face restoration, and subtitles on Apple Silicon.

        \(mode)
        Project: \(projectURL.path)
        Library: \(libraryURL.path)
        """
        alert.addButton(withTitle: "OK")
        alert.runModal()
    }

    @objc private func showLibraryInFinder(_ sender: Any?) {
        let url = libraryURL
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        NSWorkspace.shared.open(url)
    }

    @objc private func showScenesInFinder(_ sender: Any?) {
        let url = libraryURL.appendingPathComponent("scenes", isDirectory: true)
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        NSWorkspace.shared.open(url)
    }

    @objc private func openInBrowser(_ sender: Any?) {
        NSWorkspace.shared.open(appURL)
    }

    @objc private func openServerLog(_ sender: Any?) {
        if !FileManager.default.fileExists(atPath: logFileURL.path) {
            try? "No server log written yet (connected to an already-running server).\n"
                .write(to: logFileURL, atomically: true, encoding: .utf8)
        }
        NSWorkspace.shared.open(logFileURL)
    }

    @objc private func reloadPage(_ sender: Any?) {
        if isServerReady {
            webView.reload()
        } else {
            showSplash(message: "Starting Video Master local engine…")
            startOrAttachServer()
        }
    }

    @objc private func zoomReset(_ sender: Any?) {
        webView.pageZoom = 1.0
    }

    @objc private func zoomIn(_ sender: Any?) {
        webView.pageZoom = min(2.0, webView.pageZoom + 0.1)
    }

    @objc private func zoomOut(_ sender: Any?) {
        webView.pageZoom = max(0.6, webView.pageZoom - 0.1)
    }

    // MARK: - Server Lifecycle

    private func startOrAttachServer() {
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }

            if self.isServerHealthy(port: self.serverPort) {
                DispatchQueue.main.async {
                    self.ownsServer = false
                    self.loadApp()
                }
                return
            }

            // If the default port is occupied by another service, pick a free local port.
            if !self.isPortAvailable(self.serverPort) {
                if let freePort = (self.serverPort + 1 ... self.serverPort + 25).first(where: { self.isPortAvailable($0) }) {
                    self.serverPort = freePort
                }
            }

            let cliURL = self.projectURL.appendingPathComponent("venv/bin/clean-audio-gui")
            let pythonURL = self.projectURL.appendingPathComponent("venv/bin/python")
            let execURL: URL
            let args: [String]
            if FileManager.default.isExecutableFile(atPath: cliURL.path) {
                execURL = cliURL
                args = ["--no-open", "--port", "\(self.serverPort)"]
            } else if FileManager.default.isExecutableFile(atPath: pythonURL.path) {
                execURL = pythonURL
                args = ["-m", "video_audio_cleaner.gui.main", "--no-open", "--port", "\(self.serverPort)"]
            } else {
                DispatchQueue.main.async {
                    self.showError(
                        title: "Python environment not found",
                        detail: "Expected \(cliURL.path) or \(pythonURL.path). Install dependencies in \(self.projectURL.path) first."
                    )
                }
                return
            }

            let proc = Process()
            proc.executableURL = execURL
            proc.arguments = args
            proc.currentDirectoryURL = self.projectURL

            var env = ProcessInfo.processInfo.environment
            let existingPath = env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
            env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:\(existingPath)"
            env["PYTHONUNBUFFERED"] = "1"
            proc.environment = env

            let header = "=== \(kAppName) launch at \(ISO8601DateFormatter().string(from: Date())) (port \(self.serverPort)) ===\n"
            try? header.write(to: self.logFileURL, atomically: true, encoding: .utf8)
            if let fh = try? FileHandle(forWritingTo: self.logFileURL) {
                fh.seekToEndOfFile()
                proc.standardOutput = fh
                proc.standardError = fh
            }

            proc.terminationHandler = { [weak self] terminated in
                guard let self = self else { return }
                DispatchQueue.main.async {
                    if !self.isShuttingDown && !self.isServerReady {
                        self.showError(
                            title: "Local server exited unexpectedly (code \(terminated.terminationStatus))",
                            detail: "Check the server log for details: \(self.logFileURL.path)"
                        )
                    }
                }
            }

            do {
                try proc.run()
            } catch {
                DispatchQueue.main.async {
                    self.showError(title: "Failed to start local server", detail: error.localizedDescription)
                }
                return
            }

            DispatchQueue.main.async {
                self.serverProcess = proc
                self.ownsServer = true
            }

            let deadline = Date().addingTimeInterval(45)
            while Date() < deadline {
                if !proc.isRunning {
                    return
                }
                if self.isServerHealthy(port: self.serverPort) {
                    DispatchQueue.main.async {
                        self.loadApp()
                    }
                    return
                }
                Thread.sleep(forTimeInterval: 0.15)
            }

            DispatchQueue.main.async {
                self.showError(
                    title: "Timed out waiting for local server",
                    detail: "The server did not respond on port \(self.serverPort) within 45 seconds. Check \(self.logFileURL.path)."
                )
            }
        }
    }

    private func loadApp() {
        isServerReady = true
        webView.load(URLRequest(url: appURL))
    }

    private func stopManagedServer() {
        guard ownsServer, let proc = serverProcess else { return }
        isShuttingDown = true
        serverProcess = nil
        ownsServer = false

        guard proc.isRunning else { return }
        let pid = proc.processIdentifier
        kill(pid, SIGINT)

        let gracefulDeadline = Date().addingTimeInterval(3.5)
        while proc.isRunning && Date() < gracefulDeadline {
            Thread.sleep(forTimeInterval: 0.05)
        }
        if proc.isRunning {
            kill(pid, SIGTERM)
            let termDeadline = Date().addingTimeInterval(1.0)
            while proc.isRunning && Date() < termDeadline {
                Thread.sleep(forTimeInterval: 0.05)
            }
        }
        if proc.isRunning {
            kill(pid, SIGKILL)
        }
    }

    private func isPortAvailable(_ port: Int) -> Bool {
        let fd = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { Darwin.close(fd) }

        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(UInt16(port).bigEndian)
        addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))

        let result = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        return result == 0
    }

    private func isServerHealthy(port: Int) -> Bool {
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/app") else { return false }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalAndRemoteCacheData, timeoutInterval: 0.8)
        req.httpMethod = "GET"
        req.setValue("1", forHTTPHeaderField: "x-vac")

        let sem = DispatchSemaphore(value: 0)
        var healthy = false
        URLSession.shared.dataTask(with: req) { data, response, _ in
            defer { sem.signal() }
            guard let http = response as? HTTPURLResponse, http.statusCode == 200,
                  let data = data,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  obj["version"] != nil
            else { return }
            healthy = true
        }.resume()
        _ = sem.wait(timeout: .now() + 1.0)
        return healthy
    }

    private func countActiveJobs(port: Int) -> Int {
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/jobs") else { return 0 }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalAndRemoteCacheData, timeoutInterval: 1.0)
        req.httpMethod = "GET"
        req.setValue("1", forHTTPHeaderField: "x-vac")

        let sem = DispatchSemaphore(value: 0)
        var count = 0
        URLSession.shared.dataTask(with: req) { data, response, _ in
            defer { sem.signal() }
            guard let http = response as? HTTPURLResponse, http.statusCode == 200,
                  let data = data,
                  let arr = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]]
            else { return }
            count = arr.filter {
                let s = $0["state"] as? String
                return s == "running" || s == "queued"
            }.count
        }.resume()
        _ = sem.wait(timeout: .now() + 1.2)
        return count
    }

    // MARK: - Splash & Error Pages

    private func escapeHTML(_ text: String) -> String {
        text.replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;")
    }

    private func showSplash(message: String) {
        let html = """
        <!doctype html>
        <html>
        <head>
        <meta charset="utf-8">
        <style>
          :root { color-scheme: dark; --bg: #1c1c1f; --ink: #ececef; --muted: #9a9aa2; --accent: #5b8ff0; }
          html, body { height: 100%; margin: 0; background: var(--bg); color: var(--ink);
            font-family: -apple-system, BlinkMacSystemFont, sans-serif;
            display: flex; align-items: center; justify-content: center; user-select: none; }
          .card { text-align: center; }
          .spinner { width: 28px; height: 28px; margin: 0 auto 16px; border: 2.5px solid rgba(128,128,136,0.25);
            border-top-color: var(--accent); border-radius: 50%; animation: spin 0.8s linear infinite; }
          h1 { font-size: 20px; font-weight: 600; margin: 0 0 6px; letter-spacing: -0.01em; }
          p { font-size: 13px; color: var(--muted); margin: 0; }
          @keyframes spin { to { transform: rotate(360deg); } }
        </style>
        </head>
        <body>
          <div class="card">
            <div class="spinner"></div>
            <h1>\(escapeHTML(kAppName))</h1>
            <p>\(escapeHTML(message))</p>
          </div>
        </body>
        </html>
        """
        webView.loadHTMLString(html, baseURL: nil)
    }

    private func showError(title: String, detail: String) {
        let html = """
        <!doctype html>
        <html>
        <head>
        <meta charset="utf-8">
        <style>
          :root { color-scheme: dark; --bg: #1c1c1f; --ink: #ececef; --muted: #9a9aa2; --warn: #e09c38; }
          html, body { height: 100%; margin: 0; background: var(--bg); color: var(--ink);
            font-family: -apple-system, BlinkMacSystemFont, sans-serif;
            display: flex; align-items: center; justify-content: center; }
          .card { max-width: 520px; padding: 24px; text-align: center; }
          h1 { font-size: 18px; margin: 0 0 8px; color: var(--warn); }
          p { font-size: 13px; color: var(--muted); margin: 0; line-height: 1.5; word-break: break-word; }
          .hint { margin-top: 16px; font-size: 12px; }
        </style>
        </head>
        <body>
          <div class="card">
            <h1>\(escapeHTML(title))</h1>
            <p>\(escapeHTML(detail))</p>
            <p class="hint">Use <strong>File → View Server Log</strong> for details, or press <strong>⌘R</strong> to retry.</p>
          </div>
        </body>
        </html>
        """
        webView.loadHTMLString(html, baseURL: nil)
    }

    // MARK: - WKNavigationDelegate

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download)
            return
        }

        guard let url = navigationAction.request.url else {
            decisionHandler(.allow)
            return
        }

        let scheme = url.scheme?.lowercased() ?? ""
        if scheme == "about" || scheme == "blob" || scheme == "data" {
            decisionHandler(.allow)
            return
        }

        if let host = url.host?.lowercased(), host == "localhost" || host == "127.0.0.1" {
            decisionHandler(.allow)
            return
        }

        if scheme == "http" || scheme == "https" {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }

        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        if navigationResponse.canShowMIMEType {
            decisionHandler(.allow)
        } else {
            decisionHandler(.download)
        }
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        attachDownload(download)
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        attachDownload(download)
    }

    private func attachDownload(_ download: WKDownload) {
        activeDownloads[ObjectIdentifier(download)] = download
        download.delegate = self
    }

    // MARK: - WKDownloadDelegate

    func download(
        _ download: WKDownload,
        decideDestinationUsing response: URLResponse,
        suggestedFilename: String,
        completionHandler: @escaping (URL?) -> Void
    ) {
        let panel = NSSavePanel()
        panel.canCreateDirectories = true
        panel.nameFieldStringValue = suggestedFilename.isEmpty ? "video.mp4" : suggestedFilename
        panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
        panel.beginSheetModal(for: window) { response in
            guard response == .OK, let dest = panel.url else {
                completionHandler(nil)
                return
            }
            if FileManager.default.fileExists(atPath: dest.path) {
                try? FileManager.default.removeItem(at: dest)
            }
            completionHandler(dest)
        }
    }

    func downloadDidFinish(_ download: WKDownload) {
        activeDownloads.removeValue(forKey: ObjectIdentifier(download))
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        activeDownloads.removeValue(forKey: ObjectIdentifier(download))
        let nsErr = error as NSError
        if nsErr.domain == NSURLErrorDomain && nsErr.code == NSURLErrorCancelled {
            return
        }
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "Could not save file"
        alert.informativeText = error.localizedDescription
        alert.beginSheetModal(for: window)
    }

    // MARK: - WKUIDelegate

    func webView(
        _ webView: WKWebView,
        runOpenPanelWith parameters: WKOpenPanelParameters,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping ([URL]?) -> Void
    ) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = !parameters.allowsDirectories
        panel.resolvesAliases = true
        panel.beginSheetModal(for: window) { response in
            completionHandler(response == .OK ? panel.urls : nil)
        }
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptAlertPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping () -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = kAppName
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (Bool) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = kAppName
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        alert.beginSheetModal(for: window) { response in
            completionHandler(response == .alertFirstButtonReturn)
        }
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptTextInputPanelWithPrompt prompt: String,
        defaultText: String?,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (String?) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = prompt
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        field.stringValue = defaultText ?? ""
        alert.accessoryView = field
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        alert.beginSheetModal(for: window) { response in
            completionHandler(response == .alertFirstButtonReturn ? field.stringValue : nil)
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
