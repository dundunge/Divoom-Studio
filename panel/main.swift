// Divoom 律动控制面板：启动/停止 dance.py，改 control.json 热切换角色和参数。
// 编译见 panel/build.sh
import SwiftUI
import AppKit

let projectDir: String = {
    // 优先启动环境 DIVOOM_PROJECT_DIR，其次 Info.plist 的 DivoomProjectDir，最后回退 ~/Documents/Claudecode/Divoom
    let env = ProcessInfo.processInfo.environment["DIVOOM_PROJECT_DIR"] ?? ""
    if !env.isEmpty { return env }
    if let p = Bundle.main.object(forInfoDictionaryKey: "DivoomProjectDir") as? String, !p.isEmpty { return p }
    return FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Documents/Claudecode/Divoom").path
}()
let controlPath = projectDir + "/control.json"

struct Control: Codable {
    var pet: String = "eyes"
    var sens: Double = 1.0
    var delay: Double = 0.0
    var brightness: Int? = nil
    var pause: Bool = false
}

final class Model: ObservableObject {
    // 全局只有一份：窗口关了再开也还是它，不会出现"面板显示未运行、后台还在跑"
    static let shared = Model()
    @Published var ctl = Control()
    @Published var running = false
    @Published var log: [String] = []
    @Published var lastBeats = "—"
    private var proc: Process?

    init() {
        if let d = FileManager.default.contents(atPath: controlPath),
           let c = try? JSONDecoder().decode(Control.self, from: d) {
            ctl = c
        }
        NotificationCenter.default.addObserver(forName: NSApplication.willTerminateNotification,
                                               object: nil, queue: nil) { [weak self] _ in
            self?.proc?.interrupt()
            usleep(300_000)
            self?.proc?.terminate()
        }
    }

    func save() {
        let enc = JSONEncoder()
        enc.outputFormatting = [.sortedKeys]
        guard let data = try? enc.encode(ctl) else { return }   // brightness 为 nil 时省略，dance.py 按"不改亮度"处理
        try? data.write(to: URL(fileURLWithPath: controlPath), options: .atomic)
    }

    func add(_ line: String) {
        DispatchQueue.main.async {
            if let r = line.range(of: "5 秒内鼓点 ") {
                self.lastBeats = String(line[r.upperBound...])
            }
            self.log.append(line)
            if self.log.count > 200 { self.log.removeFirst(self.log.count - 200) }
        }
    }

    func start() {
        guard proc == nil else { return }
        save()
        let p = Process()
        let useLedFx = ctl.pet == "ledfx"     // 开源 LedFx 律动：另一个环境、另一个脚本
        p.executableURL = URL(fileURLWithPath: projectDir + (useLedFx ? "/.venv-ledfx/bin/python" : "/.venv/bin/python"))
        p.arguments = useLedFx ? ["-I", "-u", "ledfx_bridge.py"] : ["-I", "-u", "dance.py", "--pet", ctl.pet]
        p.currentDirectoryURL = URL(fileURLWithPath: projectDir)
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = pipe
        pipe.fileHandleForReading.readabilityHandler = { [weak self] h in
            let d = h.availableData
            guard !d.isEmpty, let s = String(data: d, encoding: .utf8) else { return }
            for l in s.split(separator: "\n") { self?.add(String(l)) }
        }
        p.terminationHandler = { [weak self] pr in
            pipe.fileHandleForReading.readabilityHandler = nil
            self?.add("—— 已退出（代码 \(pr.terminationStatus)）——")
            DispatchQueue.main.async { self?.proc = nil; self?.running = false }
        }
        do {
            try p.run()
            proc = p
            running = true
            add(useLedFx ? "—— 启动 LedFx 桥接 ——" : "—— 启动 dance.py ——")
        } catch {
            add("启动失败：\(error.localizedDescription)")
        }
    }

    func stop() {
        proc?.interrupt()               // 相当于 Ctrl+C，会打印本次统计
    }
}

struct ContentView: View {
    @ObservedObject var m = Model.shared
    @State var useBright = false
    @State var bright: Double = 60

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Circle().fill(m.running ? Color.green : Color.gray).frame(width: 10, height: 10)
                Text(m.running ? "运行中" : "未运行").font(.headline)
                Spacer()
                Text("5 秒鼓点：\(m.lastBeats)").foregroundStyle(.secondary)
            }
            HStack {
                Button(m.running ? "停止" : "开始跳舞") { m.running ? m.stop() : m.start() }
                    .keyboardShortcut(.space, modifiers: [])
                    .controlSize(.large)
                    .buttonStyle(.borderedProminent)
                Toggle("暂停（黑屏）", isOn: $m.ctl.pause).onChange(of: m.ctl.pause) { m.save() }
                    .disabled(!m.running)
            }
            Picker("角色", selection: $m.ctl.pet) {
                Text("大眼睛").tag("eyes")
                Text("小狐狸").tag("fox")
                Text("橙色方块").tag("block")
                Text("LedFx").tag("ledfx")
            }
            .pickerStyle(.segmented)
            .onChange(of: m.ctl.pet) { m.save() }
            if m.ctl.pet == "ledfx" {
                HStack {
                    Text("开源 LedFx 律动；和角色互换要先停止再开始").font(.caption).foregroundStyle(.secondary)
                    Spacer()
                    Button("打开 LedFx 换效果") {
                        NSWorkspace.shared.open(URL(string: "http://127.0.0.1:8888")!)
                    }.disabled(!m.running)
                }
            }

            VStack(alignment: .leading, spacing: 4) {
                Text("灵敏度 \(m.ctl.sens, specifier: "%.2f")（越大越容易算作鼓点）")
                Slider(value: $m.ctl.sens, in: 0.4...2.5, step: 0.05) { e in if !e { m.save() } }
            }
            VStack(alignment: .leading, spacing: 4) {
                Text("画面延迟 \(m.ctl.delay, specifier: "%.2f") 秒（画面比声音快就调大）")
                Slider(value: $m.ctl.delay, in: 0...0.6, step: 0.02) { e in if !e { m.save() } }
            }
            VStack(alignment: .leading, spacing: 4) {
                Toggle("设置亮度 \(Int(bright))", isOn: $useBright).onChange(of: useBright) {
                    m.ctl.brightness = useBright ? Int(bright) : nil; m.save()
                }
                Slider(value: $bright, in: 5...100, step: 5) { e in
                    if !e && useBright { m.ctl.brightness = Int(bright); m.save() }
                }.disabled(!useBright)
            }

            Text("日志").font(.subheadline).foregroundStyle(.secondary)
            ScrollViewReader { sv in
                ScrollView {
                    VStack(alignment: .leading, spacing: 1) {
                        ForEach(Array(m.log.enumerated()), id: \.offset) { i, l in
                            Text(l).font(.system(size: 11, design: .monospaced)).id(i)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(minHeight: 140)
                .background(Color.black.opacity(0.06))
                .onChange(of: m.log.count) { sv.scrollTo(m.log.count - 1) }
            }
        }
        .padding(18)
        .frame(width: 420, height: 520)
        .onAppear {
            if let b = m.ctl.brightness { useBright = true; bright = Double(b) }
        }
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    // 关掉窗口就退出程序；退出时 Model 会先停掉正在跑的脚本
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}

@main
struct PanelApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var delegate
    var body: some Scene {
        Window("Divoom 律动面板", id: "main") { ContentView() }
            .windowResizability(.contentSize)
    }
}
