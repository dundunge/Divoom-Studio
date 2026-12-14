// 路径、control.json 读写（保留未知字段）、面板自己的设置和收藏。
import Foundation

enum Paths {
    /// 发布版（panel/package.sh 打的 DMG，Info.plist 带 DivoomBundled）：代码和 Python 都在 .app 里
    static let bundled = (Bundle.main.object(forInfoDictionaryKey: "DivoomBundled") as? Bool) ?? false
    /// 发布版准备运行目录失败的原因；启动桥接前会提示
    static var setupError: String?

    // 优先启动环境 DIVOOM_PROJECT_DIR；发布版用 ~/Library/Application Support/Divoom Studio；
    // 其次 Info.plist 的 DivoomProjectDir（build.sh 写入），
    // 再看 app 是否就在 <项目>/panel/build/ 里，最后回退 ~/Documents/Claudecode/Divoom
    static var projectDir: String = {
        let env = ProcessInfo.processInfo.environment["DIVOOM_PROJECT_DIR"] ?? ""
        if !env.isEmpty { return env }
        if bundled { return BundledRuntime.prepare() }
        if let p = Bundle.main.object(forInfoDictionaryKey: "DivoomProjectDir") as? String, !p.isEmpty { return p }
        let guess = Bundle.main.bundleURL.deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        if FileManager.default.fileExists(atPath: guess.appendingPathComponent("ledfx_bridge.py").path) {
            return guess.path
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Documents/Claudecode/Divoom").path
    }()
    static var control: String { projectDir + "/control.json" }
    static var runtimeDir: String { projectDir + "/.runtime" }          // 已在 .gitignore
    static var ledfxConfig: String { projectDir + "/ledfx_config/config.json" }
}

/// 发布版的运行目录：Python 脚本按 `__file__` 所在目录读写 control.json、ledfx_config/ 等，
/// 而 .app 里不能写（会破坏签名）。所以在可写目录里给 .app 内每个代码文件放一个软链，
/// 目录建成真目录（__pycache__ 才不会写进 .app），两个 .venv*/bin/python 都指向自带的 Python。
/// 每次启动都重铺一遍：.app 换了位置或升级后，软链跟着更新。
enum BundledRuntime {
    static let manifestName = ".bundle-files"
    static let ledfxLauncher = "#!/bin/sh\nexec \"$(dirname \"$0\")/python\" -I -m ledfx \"$@\"\n"

    static func prepare() -> String {
        let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Divoom Studio").path
        guard let res = Bundle.main.resourceURL?.path else {
            Paths.setupError = "找不到应用自带的资源目录"
            return support
        }
        do {
            try prepare(resources: res, into: support)
        } catch {
            Paths.setupError = "准备运行目录失败（\(support)）：\(error.localizedDescription)"
        }
        return support
    }

    /// resources 里要有 app/（代码）和 python/（独立 CPython）。可单独调，打包脚本用 --prepare-runtime 自测。
    static func prepare(resources res: String, into dst: String) throws {
        let fm = FileManager.default
        let code = res + "/app"
        let python = res + "/python/bin/python3"
        guard fm.isExecutableFile(atPath: python) else {
            throw NSError(domain: "Divoom", code: 1, userInfo: [NSLocalizedDescriptionKey: "应用里缺少自带的 Python"])
        }
        try fm.createDirectory(atPath: dst, withIntermediateDirectories: true)

        var files: [String] = []
        if let e = fm.enumerator(atPath: code) {
            while let rel = e.nextObject() as? String {
                if (rel as NSString).lastPathComponent.hasPrefix(".") || rel.contains("__pycache__") { continue }
                var isDir: ObjCBool = false
                guard fm.fileExists(atPath: code + "/" + rel, isDirectory: &isDir) else { continue }
                if isDir.boolValue {
                    try fm.createDirectory(atPath: dst + "/" + rel, withIntermediateDirectories: true)
                } else {
                    files.append(rel)
                }
            }
        }
        // 上一版带过、这一版没有的文件：只删我们自己放的软链
        let manifest = dst + "/" + manifestName
        let old = ((try? String(contentsOfFile: manifest, encoding: .utf8)) ?? "")
            .split(separator: "\n").map(String.init)
        for rel in Set(old).subtracting(files) where isSymlink(dst + "/" + rel) {
            try? fm.removeItem(atPath: dst + "/" + rel)
        }
        for rel in files {
            try link(dst + "/" + rel, to: code + "/" + rel)
        }
        for venv in [".venv-ledfx", ".venv"] {
            let bin = dst + "/" + venv + "/bin"
            try fm.createDirectory(atPath: bin, withIntermediateDirectories: true)
            try link(bin + "/python", to: python)
        }
        let launcher = dst + "/.venv-ledfx/bin/ledfx"
        if (try? String(contentsOfFile: launcher, encoding: .utf8)) != ledfxLauncher {
            if isSymlink(launcher) { try fm.removeItem(atPath: launcher) }
            try ledfxLauncher.write(toFile: launcher, atomically: true, encoding: .utf8)
        }
        try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: launcher)
        try files.sorted().joined(separator: "\n").write(toFile: manifest, atomically: true, encoding: .utf8)
    }

    static func isSymlink(_ p: String) -> Bool {
        (try? FileManager.default.attributesOfItem(atPath: p)[.type] as? FileAttributeType) == .typeSymbolicLink
    }

    /// 放一个指向 target 的软链；已有同名软链就换掉，用户自己放的普通文件不动。
    static func link(_ path: String, to target: String) throws {
        let fm = FileManager.default
        if isSymlink(path) {
            if (try? fm.destinationOfSymbolicLink(atPath: path)) == target { return }
            try fm.removeItem(atPath: path)
        } else if fm.fileExists(atPath: path) {
            return
        }
        try fm.createSymbolicLink(atPath: path, withDestinationPath: target)
    }
}

/// 读写一个 JSON 对象文件；写入时整体原子替换。
enum JSONFile {
    static func read(_ path: String) -> [String: Any]? {
        guard let d = FileManager.default.contents(atPath: path),
              let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return nil }
        return o
    }

    @discardableResult
    static func write(_ obj: Any, to path: String) -> Bool {
        guard JSONSerialization.isValidJSONObject(obj),
              let d = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys, .withoutEscapingSlashes])
        else { return false }
        try? FileManager.default.createDirectory(atPath: (path as NSString).deletingLastPathComponent,
                                                 withIntermediateDirectories: true)
        return (try? d.write(to: URL(fileURLWithPath: path), options: .atomic)) != nil
    }
}

/// control.json：只改面板认识的键，其余字段（如 lead）原样保留。每次写前重新读文件，不覆盖别人刚改的内容。
final class ControlStore: ObservableObject {
    static let shared = ControlStore()
    static let pets = ["ledfx", "eyes", "fox", "block"]
    static let scenes = ["music", "auto", "clock"]

    @Published private(set) var pet = "eyes"
    @Published private(set) var sens = 1.0
    @Published private(set) var delay = 0.0
    @Published private(set) var brightness: Int? = nil
    @Published private(set) var pause = false
    @Published private(set) var scene = "music"
    @Published private(set) var aiEnabled = false
    @Published private(set) var lastError: String?

    private var lastMtime: Date?
    private var timer: Timer?

    init(watch: Bool = true) {
        reload()
        guard watch else { return }
        // 别人（Claude / 终端）改了 control.json，面板跟着显示
        timer = Timer.scheduledTimer(withTimeInterval: 1.5, repeats: true) { [weak self] _ in
            guard let self else { return }
            if self.mtime() != self.lastMtime { self.reload() }
        }
    }

    private func mtime() -> Date? {
        (try? FileManager.default.attributesOfItem(atPath: Paths.control))?[.modificationDate] as? Date
    }

    func reload() {
        lastMtime = mtime()
        guard let o = JSONFile.read(Paths.control) else { return }
        apply(o)
    }

    private func apply(_ o: [String: Any]) {
        if let v = o["pet"] as? String, Self.pets.contains(v), v != pet { pet = v }
        if let v = (o["sens"] as? NSNumber)?.doubleValue, v != sens { sens = v }
        if let v = (o["delay"] as? NSNumber)?.doubleValue, v != delay { delay = v }
        let b = (o["brightness"] as? NSNumber)?.intValue
        if b != brightness { brightness = b }
        if let v = o["pause"] as? Bool, v != pause { pause = v }
        let s = (o["scene"] as? String).flatMap { Self.scenes.contains($0) ? $0 : nil } ?? "music"
        if s != scene { scene = s }
        let ai = o["ai_enabled"] as? Bool ?? false
        if ai != aiEnabled { aiEnabled = ai }
    }

    /// 改一个键（nil = 删掉这个键），其余字段保留。
    @discardableResult
    func set(_ key: String, _ value: Any?) -> Bool {
        var o: [String: Any] = [:]
        if FileManager.default.fileExists(atPath: Paths.control) {
            guard let cur = JSONFile.read(Paths.control) else {
                lastError = "control.json 不是合法 JSON，为免覆盖别人的内容，没有写入"
                return false
            }
            o = cur
        }
        if let value { o[key] = value } else { o.removeValue(forKey: key) }
        guard JSONFile.write(o, to: Paths.control) else {
            lastError = "写 control.json 失败"
            return false
        }
        lastError = nil
        lastMtime = mtime()
        apply(o)
        return true
    }

    @discardableResult
    func setPet(_ v: String) -> Bool { set("pet", v) }
    func setSens(_ v: Double) { set("sens", (v * 100).rounded() / 100) }
    func setDelay(_ v: Double) { set("delay", (v * 100).rounded() / 100) }
    func setBrightness(_ v: Int?) { set("brightness", v) }
    func setPause(_ v: Bool) { set("pause", v) }
    func setScene(_ v: String) { set("scene", v) }
    func setAI(_ v: Bool) { set("ai_enabled", v) }
}

/// 面板自己的设置，存在项目 .runtime/ 里。
final class Settings: ObservableObject {
    static let shared = Settings()
    private var path: String { Paths.runtimeDir + "/studio_settings.json" }

    /// 关窗后留在菜单栏后台（默认关：关窗即退出）
    @Published var keepInMenuBar = false { didSet { save() } }
    /// ledfx_bridge.py --latency，只在启动时生效
    @Published var latency = "balanced" { didSet { save() } }

    private var loading = false
    init() {
        loading = true
        if let o = JSONFile.read(path) {
            keepInMenuBar = o["keep_in_menu_bar"] as? Bool ?? false
            if let l = o["latency"] as? String, ["balanced", "low"].contains(l) { latency = l }
        }
        loading = false
    }

    private func save() {
        guard !loading else { return }
        JSONFile.write(["keep_in_menu_bar": keepInMenuBar, "latency": latency], to: path)
    }
}

struct Favorite: Identifiable, Equatable {
    let id: String
    var name: String
    var type: String
    var config: [String: Any]

    static func == (a: Favorite, b: Favorite) -> Bool { a.id == b.id && a.name == b.name && a.type == b.type }

    var json: [String: Any] { ["id": id, "name": name, "type": type, "config": config] }
    init(id: String = UUID().uuidString, name: String, type: String, config: [String: Any]) {
        self.id = id; self.name = name; self.type = type; self.config = config
    }
    init?(_ o: [String: Any]) {
        guard let id = o["id"] as? String, let name = o["name"] as? String, let type = o["type"] as? String
        else { return nil }
        self.init(id: id, name: name, type: type, config: o["config"] as? [String: Any] ?? [:])
    }
}

/// 收藏的 LedFx 效果预设（类型 + 参数），存在项目 .runtime/ 里。
final class FavoriteStore: ObservableObject {
    static let shared = FavoriteStore()
    private var path: String { Paths.runtimeDir + "/studio_favorites.json" }
    @Published private(set) var items: [Favorite] = []

    init() {
        if let o = JSONFile.read(path), let arr = o["favorites"] as? [[String: Any]] {
            items = arr.compactMap(Favorite.init)
        }
    }

    func add(_ f: Favorite) { items.append(f); save() }
    func remove(_ id: String) { items.removeAll { $0.id == id }; save() }
    private func save() { JSONFile.write(["favorites": items.map(\.json)], to: path) }
}
