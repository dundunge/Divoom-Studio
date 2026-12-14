// Divoom Studio：程序入口、关窗/退出逻辑、菜单栏。编译见 panel/build.sh
import SwiftUI
import AppKit

@main
enum Entry {
    static func main() {
        if CommandLine.arguments.contains("--selftest") {
            exit(SelfTest.run() ? 0 : 1)
        }
        // 打包脚本自测：按发布版的方式把运行目录铺到指定位置
        if let i = CommandLine.arguments.firstIndex(of: "--prepare-runtime"), i + 1 < CommandLine.arguments.count {
            do {
                try BundledRuntime.prepare(resources: Bundle.main.resourceURL!.path, into: CommandLine.arguments[i + 1])
                exit(0)
            } catch {
                FileHandle.standardError.write(Data("✕ \(error.localizedDescription)\n".utf8))
                exit(1)
            }
        }
        if let i = CommandLine.arguments.firstIndex(of: "--snapshot"), i + 1 < CommandLine.arguments.count {
            exit(SelfTest.snapshot(CommandLine.arguments[i + 1]) ? 0 : 1)
        }
        StudioApp.main()
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    private var quitting = false

    /// 默认关窗即退出；勾了“菜单栏后台运行”就留在菜单栏
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        !Settings.shared.keepInMenuBar
    }

    /// 退出前先让桥接自己收尾（不阻塞主线程），收尾完或兜底超时后再真正退出
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        let r = Runner.shared
        if r.phase == .idle { return .terminateNow }
        if quitting { return .terminateLater }
        quitting = true
        var replied = false
        let reply = {
            guard !replied else { return }
            replied = true
            NSApp.reply(toApplicationShouldTerminate: true)
        }
        r.shutdown(reply)
        DispatchQueue.main.asyncAfter(deadline: .now() + r.interruptTimeout + r.terminateTimeout + 3, execute: reply)
        return .terminateLater
    }
}

struct StudioApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var delegate
    @ObservedObject private var runner = Runner.shared

    /// 默认高度按屏幕可用高度收：大屏给足，1024×768 / 小 MacBook 上不超出屏幕，多出的靠滚动
    static var defaultHeight: CGFloat {
        let visible = NSScreen.main?.visibleFrame.height ?? 800
        return max(ContentView.minHeight, min(ContentView.idealHeight, visible - 40))
    }

    var body: some Scene {
        Window("Divoom Studio", id: "main") { ContentView() }
            .windowResizability(.contentMinSize)
            .defaultSize(width: ContentView.idealWidth, height: Self.defaultHeight)
        MenuBarExtra {
            MenuContent(runner: runner, ctl: ControlStore.shared, fx: LedFxModel.shared,
                        favs: FavoriteStore.shared, settings: Settings.shared)
        } label: {
            Image(systemName: runner.phase == .running ? "square.grid.3x3.fill" : "square.grid.3x3")
        }
        .menuBarExtraStyle(.menu)
    }
}

struct MenuContent: View {
    @ObservedObject var runner: Runner
    @ObservedObject var ctl: ControlStore
    @ObservedObject var fx: LedFxModel
    @ObservedObject var favs: FavoriteStore
    @ObservedObject var settings: Settings
    @Environment(\.openWindow) private var openWindow
    @State private var liveState: String?

    private var statusLine: String {
        switch runner.phase {
        case .idle: return "未运行"
        case .checking: return "检查中…"
        case .stopping: return "停止中…"
        case .running:
            var s = Labels.pet(runner.runningPet ?? "")
            if let st = liveState { s += " · " + Labels.state(st) }
            return s
        }
    }

    var body: some View {
        Text(statusLine)
            .onReceive(runner.live.$state) { liveState = $0 }
        Divider()
        Button(runner.phase == .running ? "停止" : runner.phase == .idle ? "开始" : statusLine, action: runner.toggle)
            .disabled(runner.phase == .stopping)
        Toggle("暂停（黑屏）", isOn: Binding(get: { ctl.pause }, set: { ctl.setPause($0) }))
        Picker("模式", selection: Binding(get: { ctl.pet }, set: { runner.switchPet($0) })) {
            ForEach(ControlStore.pets, id: \.self) { Text(Labels.pet($0)).tag($0) }
        }
        if ctl.pet == "ledfx" {
            Picker("场景", selection: Binding(get: { ctl.scene }, set: { ctl.setScene($0) })) {
                ForEach(ControlStore.scenes, id: \.self) { Text(Labels.sceneOption($0)).tag($0) }
            }
            Button("下一个效果") { fx.next() }.disabled(!fx.ready || fx.busy)
            Menu("收藏") {
                ForEach(favs.items) { f in
                    Button(f.name) { fx.apply(f) }.disabled(!fx.isInstalled(f.type))
                }
                if favs.items.isEmpty { Text("还没有收藏") }
            }
            .disabled(!fx.ready)
        }
        Divider()
        Button("显示主窗口") {
            openWindow(id: "main")
            NSApp.activate(ignoringOtherApps: true)
        }
        Toggle("关窗后在菜单栏后台运行", isOn: $settings.keepInMenuBar)
        Divider()
        Button("退出 Divoom Studio") { NSApp.terminate(nil) }.keyboardShortcut("q")
    }
}
