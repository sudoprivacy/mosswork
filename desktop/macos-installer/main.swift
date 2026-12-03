import AppKit

struct InstallError: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}

func mountedImage(for bundle: URL = Bundle.main.bundleURL) throws -> URL {
    let process = Process(), output = Pipe()
    process.executableURL = URL(fileURLWithPath: "/usr/bin/hdiutil")
    process.arguments = ["info", "-plist"]
    process.standardOutput = output
    try process.run()
    let data = output.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    let info = try PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any]
    let appVolume = try bundle.resourceValues(forKeys: [.volumeURLKey]).volume?.resolvingSymlinksInPath()
    for image in info?["images"] as? [[String: Any]] ?? [] {
        let entities = image["system-entities"] as? [[String: Any]] ?? []
        for entity in entities {
            if let mount = entity["mount-point"] as? String,
               URL(fileURLWithPath: mount, isDirectory: true).resolvingSymlinksInPath() == appVolume,
               let path = image["image-path"] as? String {
                return URL(fileURLWithPath: path)
            }
        }
    }
    throw InstallError("请从下载的安装磁盘映像中打开安装器。")
}

func deployment(_ image: URL) -> URL? {
    guard image.pathExtension.lowercased() == "dmg" else { return nil }
    // Safari appends "-2" and Chrome appends " (1)" to repeated downloads.
    let stem = image.deletingPathExtension().lastPathComponent.replacingOccurrences(
        of: #"(?: \(\d+\)|-\d+)$"#, with: "", options: .regularExpression)
    let prefix = "mosswork-"
    // A dot terminates the token so browser suffixes cannot consume Base64URL bytes.
    let suffix = ".company"
    guard stem.hasPrefix(prefix), stem.hasSuffix(suffix) else { return nil }
    let token = String(stem.dropFirst(prefix.count).dropLast(suffix.count))
    guard token.utf8.count <= 224, !token.contains("=") else { return nil }
    var encoded = token
        .replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
    encoded += String(repeating: "=", count: (4 - encoded.count % 4) % 4)
    guard let data = Data(base64Encoded: encoded), let value = String(data: data, encoding: .utf8),
          let components = URLComponents(string: value), ["https", "http"].contains(components.scheme),
          let host = components.host, !host.isEmpty, components.user == nil, components.password == nil,
          components.query == nil, components.fragment == nil, components.path.isEmpty,
          let origin = components.url else { return nil }
    return origin
}

func configure(_ origin: URL) throws {
    let fm = FileManager.default
    let directory = ProcessInfo.processInfo.environment["MOSSWORK_HOME"].map { URL(fileURLWithPath: $0) }
        ?? fm.homeDirectoryForCurrentUser.appendingPathComponent(".mosswork")
    try fm.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    let file = directory.appendingPathComponent("desktop-settings.json")
    var prefs: [String: Any] = [:]
    if fm.fileExists(atPath: file.path) {
        guard let existing = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any]
        else { throw InstallError("无法读取已有的客户端配置。") }
        prefs = existing
    }
    if prefs["companyUrl"] as? String != origin.absoluteString {
        prefs["companyRemember"] = false
        prefs["companyAccountLogin"] = false
    }
    prefs["companyUrl"] = origin.absoluteString
    prefs["connectionMode"] = "company"
    try JSONSerialization.data(withJSONObject: prefs).write(to: file, options: .atomic)
}

func install(_ source: URL, at target: URL) throws {
    let fm = FileManager.default
    let work = try fm.url(for: .itemReplacementDirectory, in: .userDomainMask,
                          appropriateFor: target.deletingLastPathComponent(), create: true)
    defer { try? fm.removeItem(at: work) }
    let copy = work.appendingPathComponent("mosswork.app")
    let ditto = Process()
    ditto.executableURL = URL(fileURLWithPath: "/usr/bin/ditto")
    ditto.arguments = [source.path, copy.path]
    try ditto.run()
    ditto.waitUntilExit()
    guard ditto.terminationStatus == 0 else { throw InstallError("复制 mosswork.app 失败。") }
    if fm.fileExists(atPath: target.path) {
        _ = try fm.replaceItemAt(target, withItemAt: copy)
    } else {
        try fm.moveItem(at: copy, to: target)
    }
}

#if !INSTALLER_TEST
let app = NSApplication.shared
app.setActivationPolicy(.regular)
app.activate(ignoringOtherApps: true)
do {
    let origin = (try? mountedImage()).flatMap(deployment)
    let client = Bundle.main.bundleURL.deletingLastPathComponent().appendingPathComponent("mosswork.app")
    let target = URL(fileURLWithPath: "/Applications/mosswork.app")
    let alert = NSAlert()
    alert.messageText = "安装 mosswork"
    alert.informativeText = "安装位置：" + target.path
    if let origin { alert.informativeText += "\n企业服务器：" + origin.absoluteString }
    alert.addButton(withTitle: "安装")
    alert.addButton(withTitle: "取消")
    if alert.runModal() == .alertFirstButtonReturn {
        if !NSRunningApplication.runningApplications(withBundleIdentifier: "io.github.sudoprivacy.mosswork").isEmpty {
            throw InstallError("请先退出正在运行的 mosswork，再安装。")
        }
        try install(client, at: target)
        if let origin { try? configure(origin) }
        NSWorkspace.shared.activateFileViewerSelecting([target])
    }
} catch { NSAlert(error: error).runModal() }
#endif
