import AppKit
import WebKit
import Foundation

struct ReleaseAsset: Codable {
    let name: String
}

struct UpdateInfo: Codable {
    let tagName: String
    let htmlUrl: String
    let body: String?
    let assets: [ReleaseAsset]?
    enum CodingKeys: String, CodingKey {
        case tagName = "tag_name"
        case htmlUrl = "html_url"
        case body, assets
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, WKDownloadDelegate, WKNavigationDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var serverURL: URL!
    private var downloadDestinations: [ObjectIdentifier: URL] = [:]

    private static let releasesAPI = URL(string: "https://api.github.com/repos/connorodea/aividio/releases/latest")!
    private static let updateCheckInterval: TimeInterval = 24 * 60 * 60
    private static var currentVersion: String {
        Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0"
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let defaults = UserDefaults.standard
        let defaultURLString = Bundle.main.object(forInfoDictionaryKey: "VSDefaultServerURL") as? String
            ?? "http://localhost:3000"
        let saved = defaults.string(forKey: "serverURL") ?? defaultURLString
        serverURL = URL(string: saved) ?? URL(string: defaultURLString)!

        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Aividio"
        window.minSize = NSSize(width: 900, height: 640)
        window.center()

        let config = WKWebViewConfiguration()
        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.autoresizingMask = [.width, .height]
        window.contentView = webView
        window.makeKeyAndOrderFront(nil)

        buildMenus()
        loadServer()

        DispatchQueue.main.asyncAfter(deadline: .now() + 10) { [weak self] in
            self?.checkForUpdates(automatic: true)
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    // MARK: - Menus

    private func buildMenus() {
        let mainMenu = NSMenu()
        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "About Aividio",
                        action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Check for Updates…", action: #selector(checkForUpdatesMenuItem(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Server URL…", action: #selector(changeServerURL(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Hide Aividio", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit Aividio", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        let viewMenuItem = NSMenuItem()
        let viewMenu = NSMenu(title: "View")
        viewMenu.addItem(withTitle: "Reload", action: #selector(reload(_:)), keyEquivalent: "r")
        viewMenuItem.submenu = viewMenu
        mainMenu.addItem(viewMenuItem)

        let windowMenuItem = NSMenuItem()
        let windowMenu = NSMenu(title: "Window")
        windowMenu.addItem(withTitle: "Minimize", action: #selector(NSApplication.miniaturizeAll(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "Zoom", action: #selector(NSWindow.zoom(_:)), keyEquivalent: "")
        windowMenuItem.submenu = windowMenu
        mainMenu.addItem(windowMenuItem)

        NSApplication.shared.mainMenu = mainMenu
    }

    @objc private func reload(_ sender: Any?) {
        webView.reload()
    }

    // MARK: - Server URL

    @objc private func changeServerURL(_ sender: Any?) {
        let alert = NSAlert()
        alert.messageText = "Server URL"
        alert.informativeText = "Address of the Aividio dashboard."
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        field.stringValue = serverURL.absoluteString
        alert.accessoryView = field
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        alert.window.initialFirstResponder = field
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let text = field.stringValue.trimmingCharacters(in: .whitespaces)
        guard let url = URL(string: text), isValidServerURL(url) else {
            showError("Invalid URL", "The server URL must be an https:// URL or http://localhost.")
            return
        }
        serverURL = url
        UserDefaults.standard.set(url.absoluteString, forKey: "serverURL")
        loadServer()
    }

    private func isValidServerURL(_ url: URL) -> Bool {
        guard let host = url.host else { return false }
        if url.scheme == "https" { return true }
        if url.scheme == "http" && host == "localhost" { return true }
        return false
    }

    private func loadServer() {
        webView.load(URLRequest(url: serverURL))
    }

    private func showError(_ title: String, _ message: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        alert.runModal()
    }

    // MARK: - Updates

    @objc private func checkForUpdatesMenuItem(_ sender: Any?) {
        checkForUpdates(automatic: false)
    }

    private func checkForUpdates(automatic: Bool) {
        let now = Date().timeIntervalSince1970
        let defaults = UserDefaults.standard
        if automatic {
            let last = defaults.double(forKey: "lastUpdateCheck")
            if last > 0 && now - last < Self.updateCheckInterval { return }
        }
        defaults.set(now, forKey: "lastUpdateCheck")

        var request = URLRequest(url: Self.releasesAPI)
        request.setValue("Aividio-macOS", forHTTPHeaderField: "User-Agent")
        request.timeoutInterval = 15
        let task = URLSession.shared.dataTask(with: request) { [weak self] data, response, error in
            Task { @MainActor in
                guard let self else { return }
                if error != nil || (response as? HTTPURLResponse)?.statusCode != 200 {
                    if !automatic {
                        self.showError("Update Check Failed", "Could not reach the update server.")
                    }
                    return
                }
                guard let data, let info = try? JSONDecoder().decode(UpdateInfo.self, from: data) else {
                    if !automatic {
                        self.showError("Update Check Failed", "Could not read the update server response.")
                    }
                    return
                }
                guard self.isNewer(info.tagName, than: Self.currentVersion) else {
                    if !automatic {
                        let alert = NSAlert()
                        alert.messageText = "You're up to date"
                        alert.informativeText = "Aividio \(Self.currentVersion) is the latest version."
                        alert.runModal()
                    }
                    return
                }
                guard info.assets?.contains(where: { $0.name.hasSuffix(".dmg") }) == true else {
                    if !automatic {
                        self.showError("No Mac Update", "The latest source release has no Mac installer.")
                    }
                    return
                }
                self.showUpdateAlert(info)
            }
        }
        task.resume()
    }

    private func showUpdateAlert(_ info: UpdateInfo) {
        let version = info.tagName.hasPrefix("v") ? String(info.tagName.dropFirst()) : info.tagName
        let alert = NSAlert()
        alert.messageText = "Aividio \(version) is available"
        var notes = info.body ?? ""
        if notes.count > 600 {
            notes = String(notes.prefix(600)) + "…"
        }
        alert.informativeText = notes
        alert.addButton(withTitle: "Download")
        alert.addButton(withTitle: "Later")
        if alert.runModal() == .alertFirstButtonReturn, let url = URL(string: info.htmlUrl) {
            NSWorkspace.shared.open(url)
        }
    }

    private func isNewer(_ tag: String, than current: String) -> Bool {
        func parts(_ s: String) -> [Int] {
            let trimmed = s.hasPrefix("v") ? String(s.dropFirst()) : s
            return trimmed.split(separator: ".").map { Int($0) ?? 0 }
        }
        let a = parts(tag)
        let b = parts(current)
        for i in 0..<max(a.count, b.count) {
            let x = i < a.count ? a[i] : 0
            let y = i < b.count ? b[i] : 0
            if x != y { return x > y }
        }
        return false
    }

    // MARK: - Navigation

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 preferences: WKWebpagePreferences) async -> (WKNavigationActionPolicy, WKWebpagePreferences) {
        if let url = navigationAction.request.url,
           let scheme = url.scheme, ["http", "https"].contains(scheme),
           let host = url.host, host != serverURL.host {
            NSWorkspace.shared.open(url)
            return (.cancel, preferences)
        }
        return (.allow, preferences)
    }

    func webView(_ webView: WKWebView,
                 decidePolicyFor navigationResponse: WKNavigationResponse) async -> WKNavigationResponsePolicy {
        let response = navigationResponse.response
        if let http = response as? HTTPURLResponse,
           let disposition = (http.value(forHTTPHeaderField: "Content-Disposition"))?.lowercased(),
           disposition.contains("attachment") {
            return .download
        }
        if let mime = response.mimeType?.lowercased(),
           ["video/mp4", "application/x-subrip", "text/vtt"].contains(mime) {
            return .download
        }
        return .allow
    }

    func webView(_ webView: WKWebView,
                 navigationResponse: WKNavigationResponse,
                 didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView,
                 navigationAction: WKNavigationAction,
                 didBecome download: WKDownload) {
        download.delegate = self
    }

    // MARK: - Downloads

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String) async -> URL? {
        let fm = FileManager.default
        guard let downloadsURL = fm.urls(for: .downloadsDirectory, in: .userDomainMask).first else { return nil }
        var destination = downloadsURL.appendingPathComponent(suggestedFilename)
        let baseName = (suggestedFilename as NSString).deletingPathExtension
        let ext = (suggestedFilename as NSString).pathExtension
        var counter = 1
        while fm.fileExists(atPath: destination.path) {
            let name = ext.isEmpty ? "\(baseName)-\(counter)" : "\(baseName)-\(counter).\(ext)"
            destination = downloadsURL.appendingPathComponent(name)
            counter += 1
        }
        downloadDestinations[ObjectIdentifier(download)] = destination
        return destination
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: (Data)?) {
        downloadDestinations[ObjectIdentifier(download)] = nil
        showError("Download Failed", error.localizedDescription)
    }

    func downloadDidFinish(_ download: WKDownload) {
        let key = ObjectIdentifier(download)
        guard let url = downloadDestinations[key] else { return }
        downloadDestinations[key] = nil
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
