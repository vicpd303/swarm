// Swarm.app 본체. 파이썬 화면 서버(swarm_ui.py --app --no-open)를 띄우고 그 화면을 네이티브 창(WKWebView)에 보여준다.
// 빌드: swiftc -O -o Swarm mac/Swarm.swift -framework AppKit -framework WebKit
import AppKit
import Foundation
import WebKit

let runFile = (NSHomeDirectory() as NSString).appendingPathComponent(".swarm-ui-run.json")
let logFile = (NSHomeDirectory() as NSString).appendingPathComponent("Library/Logs/swarm.log")
let windowStyle: NSWindow.StyleMask = [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView]
let bgColor = NSColor(srgbRed: 0x0d / 255.0, green: 0x0d / 255.0, blue: 0x0f / 255.0, alpha: 1)
let dragHeight: CGFloat = 28
let trafficLightWidth: CGFloat = 80

/// 창 위쪽 28px 빈 띠. 여기서 끌면 창이 움직이고, 두 번 누르면 시스템 설정대로 확대/최소화한다.
final class DragStrip: NSView {
    override var mouseDownCanMoveWindow: Bool { true }

    override func hitTest(_ point: NSPoint) -> NSView? {
        // point는 superview 좌표. 신호등 영역과 띠 바깥은 아래(웹뷰)로 넘긴다.
        guard !isHidden, frame.contains(point) else { return nil }
        let local = convert(point, from: superview)
        if local.x < trafficLightWidth { return nil }
        return self
    }

    override func mouseDown(with event: NSEvent) {
        guard let w = window else { return }
        if event.clickCount >= 2 {
            let action = UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick") ?? "Maximize"
            switch action {
            case "Minimize": w.miniaturize(nil)
            case "None": break
            default: w.zoom(nil)
            }
            return
        }
        w.performDrag(with: event)
    }
}

func makeWindow(width: CGFloat, height: CGFloat) -> NSWindow {
    let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: width, height: height),
                     styleMask: windowStyle, backing: .buffered, defer: false)
    w.titlebarAppearsTransparent = true
    w.titleVisibility = .hidden
    if #available(macOS 11.0, *) {
        w.titlebarSeparatorStyle = .none
    }
    w.backgroundColor = bgColor
    w.appearance = NSAppearance(named: .darkAqua)
    w.minSize = NSSize(width: 720, height: 480)
    w.isReleasedWhenClosed = false
    w.title = "Swarm"
    return w
}

/// 웹뷰를 contentView 전체(y=0부터)에 깔고 그 위에 드래그 띠를 얹는다.
func install(_ web: WKWebView, in w: NSWindow) {
    let content = NSView(frame: NSRect(origin: .zero, size: w.contentRect(forFrameRect: w.frame).size))
    content.wantsLayer = true
    content.layer?.backgroundColor = bgColor.cgColor
    w.contentView = content
    web.frame = content.bounds
    web.autoresizingMask = [.width, .height]
    content.addSubview(web)
    let strip = DragStrip(frame: NSRect(x: 0, y: content.bounds.height - dragHeight,
                                        width: content.bounds.width, height: dragHeight))
    strip.autoresizingMask = [.width, .minYMargin]
    content.addSubview(strip, positioned: .above, relativeTo: web)
}

func isLocal(_ url: URL) -> Bool {
    let host = (url.host ?? "").lowercased()
    return host == "127.0.0.1" || host == "localhost"
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, NSWindowDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var popups: [NSWindow] = []
    var server: Process?
    var launchedAt = Date()
    var retryPending = false
    var loaded = false

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()
        let conf = WKWebViewConfiguration()
        conf.userContentController.addUserScript(WKUserScript(
            source: "document.documentElement.classList.add('mac');",
            injectionTime: .atDocumentStart, forMainFrameOnly: true))
        conf.preferences.javaScriptCanOpenWindowsAutomatically = true
        web = WKWebView(frame: .zero, configuration: conf)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.setValue(false, forKey: "drawsBackground")
        window = makeWindow(width: 1280, height: 860)
        install(web, in: window)
        window.center()
        window.setFrameAutosaveName("SwarmMainWindow")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        DispatchQueue.global(qos: .userInitiated).async { self.start() }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    // MARK: 메뉴

    func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Swarm 숨기기", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Swarm 종료", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem()
        main.addItem(editItem)
        let edit = NSMenu(title: "편집")
        edit.addItem(withTitle: "실행 취소", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = edit.addItem(withTitle: "다시 실행", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        edit.addItem(.separator())
        edit.addItem(withTitle: "잘라내기", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "복사", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "붙여넣기", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "모두 선택", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit

        let winItem = NSMenuItem()
        main.addItem(winItem)
        let win = NSMenu(title: "윈도우")
        win.addItem(withTitle: "최소화", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        win.addItem(withTitle: "닫기", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winItem.submenu = win
        NSApp.mainMenu = main
        NSApp.windowsMenu = win
    }

    // MARK: 시작

    func shell(_ script: String, env: [String: String] = [:], out: FileHandle? = nil) -> Process {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/zsh")
        p.arguments = ["-lic", script]
        var e = ProcessInfo.processInfo.environment
        for (k, v) in env { e[k] = v }
        p.environment = e
        p.currentDirectoryURL = URL(fileURLWithPath: NSHomeDirectory())
        p.standardInput = FileHandle(forReadingAtPath: "/dev/null")
        p.standardOutput = out ?? FileHandle.nullDevice
        p.standardError = out ?? FileHandle.nullDevice
        return p
    }

    func logHandle() -> FileHandle? {
        try? FileManager.default.createDirectory(atPath: (logFile as NSString).deletingLastPathComponent,
                                                 withIntermediateDirectories: true)
        let fd = open(logFile, O_WRONLY | O_APPEND | O_CREAT, 0o644)
        return fd >= 0 ? FileHandle(fileDescriptor: fd, closeOnDealloc: true) : nil
    }

    func start() {
        let res = Bundle.main.resourcePath ?? ""
        let log = logHandle()
        let check = shell("python3 -c \"import sys; sys.exit(sys.version_info < (3, 9))\" && git --version", out: log)
        var ok = false
        do {
            try check.run()
            check.waitUntilExit()
            ok = check.terminationStatus == 0
        } catch {}
        if !ok {
            fail("Swarm을 열 수 없음", "Python 3.9 이상과 git이 필요해. 터미널에서 xcode-select --install 을 실행한 뒤 다시 열어줘.")
            return
        }
        let p = shell("exec python3 \"$SWARM_RES/swarm_ui.py\" --app --no-open", env: ["SWARM_RES": res], out: log)
        launchedAt = Date().addingTimeInterval(-0.5)
        do {
            try p.run()
            server = p
        } catch {
            fail("Swarm을 열 수 없음", "화면 서버를 시작하지 못했어: \(error.localizedDescription)\n기록: \(logFile)")
            return
        }
        // 부모 쪽 사본은 닫는다. 자식은 자기 fd를 유지하므로 앱이 끝나도 서버 출력은 계속 기록된다.
        try? log?.close()
        poll(deadline: Date().addingTimeInterval(15)) { url in
            if let url = url {
                self.loaded = true
                self.web.load(URLRequest(url: url))
            } else {
                self.fail("Swarm 화면을 열 수 없음", "화면 서버가 응답하지 않아. 기록을 확인해줘:\n\(logFile)")
            }
        }
    }

    /// run 파일을 읽어 port/token이 살아 있으면 주소를 돌려준다.
    func readRun(requireFresh: Bool) -> URL? {
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: runFile),
              let data = FileManager.default.contents(atPath: runFile),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let token = obj["token"] as? String, !token.isEmpty else { return nil }
        var port = 0
        if let n = obj["port"] as? Int { port = n } else if let s = obj["port"] as? String, let n = Int(s) { port = n }
        guard port > 0 else { return nil }
        if requireFresh {
            // 서버 프로세스가 아직 돌고 있으면, 예전 빌드가 남긴 파일 대신 새로 쓴 파일만 믿는다
            // (main()이 예전 서버를 끈 뒤 약 1.5초 후 새 토큰으로 덮어쓴다).
            let m = attrs[.modificationDate] as? Date ?? .distantPast
            if m < launchedAt { return nil }
        }
        guard let api = URL(string: "http://127.0.0.1:\(port)/api/projects") else { return nil }
        var req = URLRequest(url: api, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 2)
        req.setValue(token, forHTTPHeaderField: "X-Token")
        let sem = DispatchSemaphore(value: 0)
        var status = 0
        URLSession.shared.dataTask(with: req) { _, resp, _ in
            status = (resp as? HTTPURLResponse)?.statusCode ?? 0
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + 3)
        guard status == 200 else { return nil }
        return URL(string: "http://127.0.0.1:\(port)/#t=\(token)")
    }

    /// 백그라운드에서 짧은 간격으로 run 파일을 확인한다. 결과는 메인 스레드로.
    func poll(deadline: Date, done: @escaping (URL?) -> Void) {
        DispatchQueue.global(qos: .userInitiated).async {
            while Date() < deadline {
                let running = self.server?.isRunning ?? false
                if let url = self.readRun(requireFresh: running) {
                    DispatchQueue.main.async { done(url) }
                    return
                }
                Thread.sleep(forTimeInterval: 0.25)
            }
            DispatchQueue.main.async { done(nil) }
        }
    }

    func fail(_ title: String, _ msg: String) {
        DispatchQueue.main.async {
            let a = NSAlert()
            a.messageText = title
            a.informativeText = msg
            a.alertStyle = .critical
            a.addButton(withTitle: "확인")
            a.runModal()
            NSApp.terminate(nil)
        }
    }

    // MARK: 재시도

    func retry(_ error: Error?) {
        if let e = error as NSError?, e.domain == NSURLErrorDomain, e.code == NSURLErrorCancelled { return }
        if let e = error as NSError?, e.domain == "WebKitErrorDomain", e.code == 102 { return }   // 다운로드 등으로 프레임 로드 중단
        guard loaded, !retryPending else { return }
        retryPending = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
            self.poll(deadline: Date().addingTimeInterval(15)) { url in
                self.retryPending = false
                if let url = url {
                    self.web.load(URLRequest(url: url))
                } else {
                    self.retry(nil)
                }
            }
        }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        if webView === web { retry(error) }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        if webView === web { retry(error) }
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        if webView === web { retry(nil) } else { webView.reload() }
    }

    // MARK: 이동 정책

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let url = navigationAction.request.url, let s = url.scheme?.lowercased(),
           s == "http" || s == "https", !isLocal(url) {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    // MARK: WKUIDelegate

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url, let s = url.scheme?.lowercased(),
           s == "http" || s == "https", !isLocal(url) {
            NSWorkspace.shared.open(url)
            return nil
        }
        let w = makeWindow(width: 900, height: 860)
        let child = WKWebView(frame: .zero, configuration: configuration)
        child.navigationDelegate = self
        child.uiDelegate = self
        child.setValue(false, forKey: "drawsBackground")
        install(child, in: w)
        w.delegate = self
        if let main = window {
            w.setFrameTopLeftPoint(NSPoint(x: main.frame.minX + 40, y: main.frame.maxY - 40))
        } else {
            w.center()
        }
        popups.append(w)
        w.makeKeyAndOrderFront(nil)
        return child
    }

    func webViewDidClose(_ webView: WKWebView) {
        webView.window?.close()
    }

    func windowWillClose(_ note: Notification) {
        guard let w = note.object as? NSWindow else { return }
        popups.removeAll { $0 === w }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = NSAlert()
        a.messageText = message
        a.addButton(withTitle: "확인")
        a.runModal()
        completionHandler()
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = NSAlert()
        a.messageText = message
        a.addButton(withTitle: "확인")
        a.addButton(withTitle: "취소")
        completionHandler(a.runModal() == .alertFirstButtonReturn)
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let p = NSOpenPanel()
        p.allowsMultipleSelection = parameters.allowsMultipleSelection
        p.canChooseFiles = true
        p.canChooseDirectories = parameters.allowsDirectories
        let finish: (NSApplication.ModalResponse) -> Void = { r in
            completionHandler(r == .OK ? p.urls : nil)
        }
        if let w = webView.window {
            p.beginSheetModal(for: w, completionHandler: finish)
        } else {
            finish(p.runModal())
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
