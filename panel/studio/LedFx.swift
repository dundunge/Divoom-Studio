// 本机 LedFx REST：换效果 / 下一个 / 配色 / 收藏。只在本面板启动的 LedFx 桥接上报就绪后才调用。
import Foundation
import Combine
import SwiftUI

struct EffectInfo: Identifiable, Equatable {
    let id: String
    let name: String
    let category: String
    let keys: Set<String>
}

struct Palette: Identifiable {
    let id: String
    let name: String
    let stops: [(r: Int, g: Int, b: Int)]

    /// LedFx 的渐变写法
    var css: String {
        let n = max(stops.count - 1, 1)
        let parts = stops.enumerated().map { i, c in "rgb(\(c.r), \(c.g), \(c.b)) \(i * 100 / n)%" }
        return "linear-gradient(90deg, " + parts.joined(separator: ", ") + ")"
    }
    var gradient: LinearGradient {
        LinearGradient(colors: stops.map { Color(red: Double($0.r) / 255, green: Double($0.g) / 255, blue: Double($0.b) / 255) },
                       startPoint: .leading, endPoint: .trailing)
    }
}

enum EffectCatalog {
    /// 快捷效果（按顺序“下一个”），只显示本机 LedFx 已安装的
    static let quick: [(id: String, name: String)] = [
        ("equalizer2d", "频谱柱"), ("waterfall2d", "瀑布"), ("noise2d", "噪声流"), ("plasma2d", "等离子"),
        ("soap2d", "肥皂膜"), ("flame2d", "火焰"), ("digitalrain2d", "数字雨"), ("game_of_life", "生命游戏"),
        ("keybeat2d", "节拍图"), ("radial", "放射"), ("concentric", "同心圆"), ("smoke2d", "烟雾"),
    ]
    static func label(_ id: String, fallback: String? = nil) -> String {
        quick.first { $0.id == id }?.name ?? fallback ?? id
    }

    static let palettes: [Palette] = [
        Palette(id: "rainbow", name: "彩虹", stops: [(255, 0, 0), (255, 120, 0), (255, 200, 0), (0, 255, 0),
                                                     (0, 199, 140), (0, 0, 255), (128, 0, 128), (255, 0, 178)]),
        Palette(id: "neon", name: "霓虹", stops: [(255, 0, 200), (140, 0, 255), (0, 220, 255)]),
        Palette(id: "ocean", name: "海洋", stops: [(0, 20, 120), (0, 120, 255), (0, 230, 220), (200, 255, 255)]),
        Palette(id: "sunset", name: "日落", stops: [(110, 0, 160), (255, 0, 80), (255, 120, 0), (255, 220, 0)]),
        Palette(id: "forest", name: "森林", stops: [(0, 80, 20), (0, 200, 60), (180, 255, 0)]),
        Palette(id: "fire", name: "冰与火", stops: [(0, 80, 255), (255, 255, 255), (255, 40, 0)]),
        Palette(id: "candy", name: "糖果", stops: [(255, 120, 200), (200, 120, 255), (120, 220, 255)]),
    ]

    /// 发给 LedFx 的参数：equalizer2d 永远关掉 filtered（平滑滤波会让柱子起落拖一拍）
    static func normalized(_ type: String, _ config: [String: Any]) -> [String: Any] {
        var c = config
        if type == "equalizer2d" { c["filtered"] = false }
        return c
    }

    /// 从 ledfx_config/config.json 取这个效果上次保存的参数（只读）
    static func savedConfig(_ type: String) -> [String: Any] {
        guard let cfg = JSONFile.read(Paths.ledfxConfig),
              let vs = cfg["virtuals"] as? [[String: Any]],
              let v = vs.first(where: { $0["id"] as? String == "divoom" }),
              let effs = v["effects"] as? [String: Any],
              let e = effs[type] as? [String: Any],
              let c = e["config"] as? [String: Any] else { return [:] }
        return c
    }

    /// 解析 GET /api/schema 的 effects，只留矩阵类
    static func parseSchema(_ o: [String: Any]) -> [EffectInfo] {
        guard let effs = o["effects"] as? [String: Any] else { return [] }
        return effs.compactMap { id, v -> EffectInfo? in
            guard let e = v as? [String: Any] else { return nil }
            let props = ((e["schema"] as? [String: Any])?["properties"] as? [String: Any]) ?? [:]
            return EffectInfo(id: id, name: e["name"] as? String ?? id,
                              category: e["category"] as? String ?? "", keys: Set(props.keys))
        }
        .filter { $0.category == "Matrix" }
        .sorted { $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending }
    }
}

final class LedFxModel: ObservableObject {
    static let shared = LedFxModel(runner: Runner.shared)
    static let virtualID = "divoom"
    static let readyStates: Set<String> = ["connected", "paused", "reconnecting"]

    @Published private(set) var ready = false
    @Published private(set) var installed: [EffectInfo] = []
    @Published private(set) var currentType: String?
    @Published private(set) var currentConfig: [String: Any] = [:]
    @Published private(set) var busy = false
    @Published var message: String?

    var base = URL(string: "http://127.0.0.1:8888/api")!
    private let session: URLSession
    private var bag = Set<AnyCancellable>()
    private var epoch = 0                    // 就绪每变一次 +1：上一次会话晚到的响应一律丢弃
    private var writes = 0                   // 每次改效果 +1：改之前发出的查询结果不再覆盖
    private var offline = false              // 只有 --snapshot 置位：不发任何请求

    init(runner: Runner) {
        let c = URLSessionConfiguration.ephemeral
        c.timeoutIntervalForRequest = 4
        c.timeoutIntervalForResource = 6
        c.connectionProxyDictionary = [:]
        c.urlCache = nil
        session = URLSession(configuration: c)
        let ok: (Phase, BridgeKind?, String?, String?) -> Bool = { phase, kind, state, audio in
            guard phase == .running, kind == .ledfx, let state, Self.readyStates.contains(state) else { return false }
            return audio != "error"
        }
        Publishers.CombineLatest4(runner.$phase, runner.$kind, runner.live.$state, runner.live.$audio)
            .map(ok)
            .removeDuplicates()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] (r: Bool) in self?.setReady(r) }
            .store(in: &bag)
    }

    /// 自测会直接调来模拟会话切换
    func setReady(_ r: Bool) {
        epoch += 1
        ready = r
        if r { refresh() } else { busy = false }
    }

    /// 只给 --snapshot 离屏截图用：不联网，直接摆出已就绪的效果列表和当前效果。
    func simulateForSnapshot(installed: [EffectInfo], type: String, config: [String: Any]) {
        offline = true
        self.installed = installed
        currentType = type
        currentConfig = config
        busy = false
        message = nil
        ready = true
    }

    // MARK: 查询
    var quickInstalled: [(id: String, name: String)] {
        let ids = Set(installed.map(\.id))
        return EffectCatalog.quick.filter { ids.contains($0.id) }
    }
    func isInstalled(_ id: String) -> Bool { installed.contains { $0.id == id } }
    var supportsPalette: Bool {
        guard let t = currentType else { return false }
        return installed.first { $0.id == t }?.keys.contains("gradient") ?? false
    }
    var currentLabel: String {
        guard let t = currentType else { return "—" }
        return EffectCatalog.label(t, fallback: installed.first { $0.id == t }?.name)
    }

    // MARK: 动作
    func refresh() {
        guard ready else { return }
        request("GET", "/schema") { [weak self] o in
            guard let self else { return }
            self.installed = EffectCatalog.parseSchema(o)
            self.refreshCurrent()
        }
    }

    func refreshCurrent() {
        guard ready else { return }
        let w = writes
        request("GET", "/virtuals/\(Self.virtualID)") { [weak self] o in
            guard let self, self.writes == w else { return }      // 查询途中又改了效果：以改的结果为准
            let v = o[Self.virtualID] as? [String: Any]
            let e = v?["effect"] as? [String: Any]
            self.currentType = e?["type"] as? String
            self.currentConfig = e?["config"] as? [String: Any] ?? [:]
        }
    }

    func setEffect(_ type: String) {
        guard isInstalled(type) else { message = "本机 LedFx 没有安装效果 \(type)"; return }
        post(type: type, config: EffectCatalog.savedConfig(type))
    }

    func next() {
        let list = quickInstalled.map(\.id)
        guard !list.isEmpty else { return }
        let i = currentType.flatMap { list.firstIndex(of: $0) } ?? -1
        setEffect(list[(i + 1) % list.count])
    }

    func setPalette(_ p: Palette) {
        guard let t = currentType, supportsPalette else { return }
        var c = currentConfig
        c["gradient"] = p.css
        post(type: t, config: c)
    }

    func apply(_ f: Favorite) {
        guard isInstalled(f.type) else { message = "收藏「\(f.name)」用的效果 \(f.type) 本机没装"; return }
        post(type: f.type, config: f.config)
    }

    func favoriteFromCurrent() -> Favorite? {
        guard let t = currentType else { return nil }
        var name = currentLabel
        if let g = currentConfig["gradient"] as? String,
           let p = EffectCatalog.palettes.first(where: { $0.css == g }) { name += " · " + p.name }
        return Favorite(name: name, type: t, config: EffectCatalog.normalized(t, currentConfig))
    }

    private func post(type: String, config: [String: Any]) {
        guard ready, !busy else { return }
        let body: [String: Any] = ["type": type, "config": EffectCatalog.normalized(type, config)]
        writes += 1
        request("POST", "/virtuals/\(Self.virtualID)/effects", body: body) { [weak self] o in
            if let e = o["effect"] as? [String: Any] {
                self?.currentType = e["type"] as? String ?? type
                self?.currentConfig = e["config"] as? [String: Any] ?? [:]
            } else {
                self?.refreshCurrent()
            }
        }
    }

    /// 发请求；回调在主线程，失败写 message。发请求前和回来后都再确认一次就绪且仍是同一次会话。
    private func request(_ method: String, _ path: String, body: [String: Any]? = nil,
                         _ done: @escaping ([String: Any]) -> Void) {
        guard ready, !offline else { return }
        let sent = epoch
        var r = URLRequest(url: base.appendingPathComponent(String(path.dropFirst())))
        r.httpMethod = method
        if let body {
            r.httpBody = try? JSONSerialization.data(withJSONObject: body)
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        if method != "GET" { busy = true }
        session.dataTask(with: r) { [weak self] data, resp, err in
            DispatchQueue.main.async {
                guard let self, self.epoch == sent else { return }   // 会话已换：不动 busy / 状态 / 提示
                if method != "GET" { self.busy = false }
                guard self.ready else { return }
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                guard err == nil, (200..<300).contains(code), let data,
                      let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
                    var why = err?.localizedDescription ?? "HTTP \(code)"
                    if let data, let o = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                       let p = o["payload"] as? [String: Any], let m = p["reason"] as? String { why = m }
                    self.message = "LedFx 请求失败：\(why)"
                    return
                }
                self.message = nil
                done(o)
            }
        }.resume()
    }
}
