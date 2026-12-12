// 主窗口界面
import SwiftUI
import AppKit

// MARK: - 小部件

struct Card<Content: View>: View {
    let title: String
    var trailing: AnyView? = nil
    @ViewBuilder let content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(title).font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
                Spacer()
                trailing
            }
            content
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .controlBackgroundColor)))
        .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(Color(nsColor: .separatorColor).opacity(0.6)))
    }
}

struct Chip: View {
    let title: String
    var selected = false
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 12, weight: selected ? .semibold : .regular))
                .lineLimit(1)
                .frame(maxWidth: .infinity)
                .padding(.vertical, 5)
                .padding(.horizontal, 6)
                .background(RoundedRectangle(cornerRadius: 6)
                    .fill(selected ? Color.accentColor.opacity(0.22) : Color.primary.opacity(0.06)))
                .overlay(RoundedRectangle(cornerRadius: 6)
                    .strokeBorder(selected ? Color.accentColor.opacity(0.8) : .clear))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

func stateColor(_ s: String?) -> Color {
    switch s {
    case "connected": return .green
    case "connecting", "reconnecting": return .orange
    case "paused": return .blue
    case "audio_error": return .red
    case nil: return .gray.opacity(0.5)
    default: return .gray
    }
}

// MARK: - 16×16 点阵

struct LEDMatrix: View {
    @ObservedObject var frames: FrameStore
    var dimmed = false

    var body: some View {
        Canvas { ctx, size in
            let n = 16
            let cell = min(size.width, size.height) / CGFloat(n)
            let gap = max(1, cell * 0.12)
            let bytes = frames.frame.map { [UInt8]($0) }
            func rect(_ i: Int) -> CGRect {
                CGRect(x: CGFloat(i % n) * cell + gap / 2, y: CGFloat(i / n) * cell + gap / 2,
                       width: cell - gap, height: cell - gap)
            }
            func color(_ i: Int) -> Color? {
                guard let b = bytes else { return nil }
                let r = b[i * 3], g = b[i * 3 + 1], bl = b[i * 3 + 2]
                if r < 6 && g < 6 && bl < 6 { return nil }
                return Color(red: Double(r) / 255, green: Double(g) / 255, blue: Double(bl) / 255)
            }
            // 灭灯底
            for i in 0..<(n * n) {
                ctx.fill(Path(roundedRect: rect(i), cornerRadius: cell * 0.22), with: .color(Color(white: 0.13)))
            }
            guard bytes != nil else { return }
            // 光晕
            ctx.drawLayer { g in
                g.addFilter(.blur(radius: cell * 0.45))
                g.opacity = 0.55
                for i in 0..<(n * n) { if let c = color(i) { g.fill(Path(rect(i).insetBy(dx: -1, dy: -1)), with: .color(c)) } }
            }
            for i in 0..<(n * n) {
                if let c = color(i) { ctx.fill(Path(roundedRect: rect(i), cornerRadius: cell * 0.22), with: .color(c)) }
            }
        }
        .padding(8)
        .background(RoundedRectangle(cornerRadius: 12).fill(Color(red: 0.04, green: 0.04, blue: 0.06)))
        .opacity(dimmed ? 0.45 : 1)
        .aspectRatio(1, contentMode: .fit)
    }
}

struct PreviewPanel: View {
    @ObservedObject var runner: Runner
    @ObservedObject var live: LiveStatus

    var body: some View {
        ZStack {
            LEDMatrix(frames: live.frames, dimmed: live.state == "paused")
            if live.frames.frame == nil {
                Text(runner.phase == .idle ? "未运行" : "等待画面…")
                    .font(.system(size: 12)).foregroundStyle(.white.opacity(0.55))
            } else if live.state == "paused" {
                Label("已暂停", systemImage: "pause.fill")
                    .font(.system(size: 12, weight: .semibold)).foregroundStyle(.white)
                    .padding(.horizontal, 10).padding(.vertical, 5)
                    .background(Capsule().fill(.black.opacity(0.6)))
            }
        }
        .frame(width: 196, height: 196)
    }
}

struct StatusList: View {
    @ObservedObject var runner: Runner
    @ObservedObject var live: LiveStatus

    private var process: String {
        switch runner.phase {
        case .idle: return "未运行"
        case .checking: return "检查中…"
        case .stopping: return "停止中…"
        case .running: return "运行中 · " + Labels.pet(runner.runningPet ?? "")
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            row("进程", process, dot: runner.phase == .running ? .green : (runner.phase == .idle ? .gray.opacity(0.5) : .orange))
            row("屏幕", Labels.state(live.state), dot: stateColor(live.state))
            row("音频", Labels.audio(live.audio),
                dot: live.audio == "active" ? .green : live.audio == "error" ? .red : live.audio == nil ? .gray.opacity(0.5) : .yellow)
            row("场景", Labels.scene(live.scene))
            row("帧率", live.fps.map { String(format: "%.1f fps", $0) } ?? "—")
            row("推屏延时", live.ms.map { String(format: "%.0f ms", $0) } ?? "—")
            if runner.phase == .running && !live.reported {
                Text("桥接还没上报状态").font(.system(size: 11)).foregroundStyle(.secondary)
            }
            Spacer(minLength: 0)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func row(_ k: String, _ v: String, dot: Color? = nil) -> some View {
        HStack(spacing: 6) {
            Text(k).foregroundStyle(.secondary).frame(width: 58, alignment: .leading)
            if let dot { Circle().fill(dot).frame(width: 7, height: 7) }
            Text(v).fontWeight(.medium).monospacedDigit().lineLimit(1)
        }
        .font(.system(size: 13))
    }
}

// MARK: - 主窗口

struct ContentView: View {
    @ObservedObject var runner = Runner.shared
    @ObservedObject var ctl = ControlStore.shared
    @ObservedObject var settings = Settings.shared

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // 头部和提示固定在顶上，开始/停止始终可见
            VStack(alignment: .leading, spacing: 10) {
                header
                if let n = runner.notice { banner(n) }
                if let e = ctl.lastError { banner(Notice(text: e, isError: true)) }
            }
            .padding(.horizontal, 16)
            .padding(.top, 14)
            .padding(.bottom, 10)
            Divider().opacity(0.6)
            // 其余内容可以上下滚动：小屏不截断，展开效果/日志时窗口也不跳高
            ScrollViewReader { proxy in
                ScrollView(.vertical) {
                    VStack(alignment: .leading, spacing: 12) {
                        HStack(alignment: .top, spacing: 16) {
                            PreviewPanel(runner: runner, live: runner.live)
                            StatusList(runner: runner, live: runner.live)
                        }
                        modeCard
                        if ctl.pet == "ledfx" { LedFxCard(runner: runner, fx: LedFxModel.shared, ctl: ctl, settings: settings) }
                        else { PetCard(ctl: ctl) }
                        DisplayCard(ctl: ctl)
                        LogSection(runner: runner) { opened in
                            guard opened else { return }
                            // 展开日志后滚到日志底部，免得它藏在窗口下沿外面
                            DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) {
                                withAnimation(.easeInOut(duration: 0.2)) { proxy.scrollTo(Self.logAnchor, anchor: .bottom) }
                            }
                        }
                        Toggle("关闭窗口后在菜单栏后台运行", isOn: $settings.keepInMenuBar)
                            .toggleStyle(.checkbox).font(.system(size: 12)).foregroundStyle(.secondary)
                            .id(Self.logAnchor)
                    }
                    .padding(.horizontal, 16)
                    .padding(.top, 12)
                    .padding(.bottom, 16)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .scrollIndicators(.automatic)
            }
        }
        .frame(minWidth: Self.minWidth, idealWidth: Self.idealWidth, maxWidth: .infinity,
               minHeight: Self.minHeight, idealHeight: Self.idealHeight, maxHeight: .infinity, alignment: .top)
    }

    static let minWidth: CGFloat = 500
    static let idealWidth: CGFloat = 540
    static let minHeight: CGFloat = 400
    /// 静态内容约 770 高；理想高度留够，再大就靠滚动
    static let idealHeight: CGFloat = 800
    private static let logAnchor = "content-bottom"

    private var header: some View {
        HStack(spacing: 10) {
            Image(systemName: "square.grid.4x3.fill").font(.system(size: 18)).foregroundStyle(.tint)
            Text("Divoom Studio").font(.system(size: 17, weight: .semibold))
            Spacer()
            Button(action: runner.toggle) {
                switch runner.phase {
                case .idle: Label("开始", systemImage: "play.fill")
                case .checking: Label("检查中…", systemImage: "hourglass")
                case .running: Label("停止", systemImage: "stop.fill")
                case .stopping: Label("停止中…", systemImage: "hourglass")
                }
            }
            .keyboardShortcut(.space, modifiers: [])
            .controlSize(.large)
            .buttonStyle(.borderedProminent)
            .tint(runner.phase == .running ? .red : .accentColor)
            .disabled(runner.phase == .stopping)
        }
    }

    private func banner(_ n: Notice) -> some View {
        HStack(alignment: .top, spacing: 8) {
            Image(systemName: n.isError ? "exclamationmark.triangle.fill" : "info.circle.fill")
                .foregroundStyle(n.isError ? .orange : .blue)
            Text(n.text).font(.system(size: 12)).lineLimit(4).fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled).help(n.text)
            Spacer()
            if runner.notice == n {
                Button { runner.notice = nil } label: { Image(systemName: "xmark") }.buttonStyle(.plain)
            }
        }
        .padding(10)
        .background(RoundedRectangle(cornerRadius: 8).fill((n.isError ? Color.orange : .blue).opacity(0.12)))
    }

    private var modeCard: some View {
        Card(title: "模式") {
            Picker("", selection: Binding(get: { ctl.pet }, set: { runner.switchPet($0) })) {
                ForEach(ControlStore.pets, id: \.self) { Text(Labels.pet($0)).tag($0) }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .disabled(runner.phase == .checking)
            if runner.phase != .idle, let cur = runner.runningPet, BridgeKind.of(cur) != BridgeKind.of(ctl.pet) {
                Text("正在切换：等当前桥接收尾退出后自动启动\(Labels.pet(ctl.pet))")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }
    }
}

// MARK: - LedFx

struct LedFxCard: View {
    @ObservedObject var runner: Runner
    @ObservedObject var fx: LedFxModel
    @ObservedObject var ctl: ControlStore
    @ObservedObject var settings: Settings
    @ObservedObject var favs = FavoriteStore.shared

    private let cols = [GridItem(.adaptive(minimum: 74), spacing: 6)]

    var body: some View {
        Card(title: "LedFx 律动", trailing: AnyView(
            Button("打开 LedFx 网页") { NSWorkspace.shared.open(URL(string: "http://127.0.0.1:8888")!) }
                .buttonStyle(.link).font(.system(size: 12)).disabled(!fx.ready))) {
            HStack {
                Text("场景").frame(width: 58, alignment: .leading).foregroundStyle(.secondary)
                Picker("", selection: Binding(get: { ctl.scene }, set: { ctl.setScene($0) })) {
                    ForEach(ControlStore.scenes, id: \.self) { Text(Labels.sceneOption($0)).tag($0) }
                }
                .pickerStyle(.segmented).labelsHidden().frame(width: 200)
                Spacer()
                Toggle("AI 任务提示", isOn: Binding(get: { ctl.aiEnabled }, set: { ctl.setAI($0) }))
                    .toggleStyle(.switch).controlSize(.small)
                    .help("在屏幕上提示本项目 tmp/ai-jobs 里的任务状态（由桥接读取）")
            }
            .font(.system(size: 12))

            Divider()
            HStack {
                Text("效果").frame(width: 58, alignment: .leading).foregroundStyle(.secondary)
                Text(fx.currentLabel).fontWeight(.medium)
                Spacer()
                Menu("全部效果") {
                    ForEach(fx.installed) { e in
                        Button(EffectCatalog.label(e.id, fallback: e.name)) { fx.setEffect(e.id) }
                    }
                }
                .menuStyle(.borderlessButton).fixedSize().disabled(!fx.ready || fx.installed.isEmpty)
                Button { fx.next() } label: { Label("下一个", systemImage: "forward.fill") }
                    .disabled(!fx.ready || fx.busy || fx.quickInstalled.isEmpty)
            }
            .font(.system(size: 12))
            LazyVGrid(columns: cols, spacing: 6) {
                ForEach(fx.quickInstalled, id: \.id) { e in
                    Chip(title: e.name, selected: fx.currentType == e.id) { fx.setEffect(e.id) }
                }
            }
            .disabled(!fx.ready || fx.busy)

            HStack(spacing: 8) {
                Text("配色").frame(width: 58, alignment: .leading).foregroundStyle(.secondary)
                ForEach(EffectCatalog.palettes) { p in
                    Button { fx.setPalette(p) } label: {
                        Capsule().fill(p.gradient).frame(width: 34, height: 16)
                            .overlay(Capsule().strokeBorder(
                                (fx.currentConfig["gradient"] as? String) == p.css ? Color.primary : .clear, lineWidth: 1.5))
                    }
                    .buttonStyle(.plain).help(p.name)
                }
                Spacer()
            }
            .font(.system(size: 12))
            .disabled(!fx.ready || fx.busy || !fx.supportsPalette)
            .opacity(fx.ready && fx.supportsPalette ? 1 : 0.4)

            HStack(alignment: .top, spacing: 6) {
                Text("收藏").frame(width: 58, alignment: .leading).foregroundStyle(.secondary).font(.system(size: 12))
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(favs.items) { f in
                            Chip(title: f.name, selected: false) { fx.apply(f) }
                                .fixedSize()
                                .disabled(!fx.ready || fx.busy || !fx.isInstalled(f.type))
                                .contextMenu { Button("删除收藏", role: .destructive) { favs.remove(f.id) } }
                        }
                        if favs.items.isEmpty {
                            Text("还没有收藏，右侧把当前效果加进来").font(.system(size: 11)).foregroundStyle(.secondary)
                        }
                    }
                }
                Button { if let f = fx.favoriteFromCurrent() { favs.add(f) } } label: { Image(systemName: "star") }
                    .help("收藏当前效果和配色（右键收藏可删除）")
                    .disabled(!fx.ready || fx.currentType == nil)
            }

            if let m = fx.message {
                Text(m).font(.system(size: 11)).foregroundStyle(.orange)
            } else if !fx.ready {
                Text(runner.phase == .running && runner.kind == .ledfx
                     ? "等待桥接上报就绪（已连接）后才能换效果" : "LedFx 桥接运行并就绪后可换效果")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            }

            Divider()
            HStack {
                Text("延迟").frame(width: 58, alignment: .leading).foregroundStyle(.secondary)
                Picker("", selection: $settings.latency) {
                    Text("均衡").tag("balanced")
                    Text("低延迟").tag("low")
                }
                .pickerStyle(.segmented).labelsHidden().frame(width: 140)
                Text(runner.phase == .running && runner.kind == .ledfx && runner.startedLatency != settings.latency
                     ? "下次启动生效" : "启动时生效")
                    .foregroundStyle(.secondary)
                Spacer()
            }
            .font(.system(size: 12))
        }
    }
}

// MARK: - 角色参数（只对大眼睛 / 小狐狸 / 方块）

struct PetCard: View {
    @ObservedObject var ctl: ControlStore
    @State private var sens: Double?
    @State private var delay: Double?

    var body: some View {
        Card(title: "角色参数") {
            slider("灵敏度", value: sens ?? ctl.sens, range: 0.4...2.5, step: 0.05, fmt: "%.2f",
                   hint: "越大越容易算作鼓点", set: { sens = $0 }, commit: { if let s = sens { ctl.setSens(s) }; sens = nil })
            slider("画面延迟", value: delay ?? ctl.delay, range: 0...0.6, step: 0.02, fmt: "%.2f 秒",
                   hint: "画面比声音快就调大", set: { delay = $0 }, commit: { if let d = delay { ctl.setDelay(d) }; delay = nil })
        }
    }

    private func slider(_ name: String, value: Double, range: ClosedRange<Double>, step: Double, fmt: String,
                        hint: String, set: @escaping (Double) -> Void, commit: @escaping () -> Void) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack {
                Text(name)
                Text(String(format: fmt, value)).monospacedDigit().fontWeight(.medium)
                Spacer()
                Text(hint).foregroundStyle(.secondary)
            }
            .font(.system(size: 12))
            Slider(value: Binding(get: { value }, set: set), in: range, step: step) { editing in
                if !editing { commit() }
            }
        }
    }
}

// MARK: - 显示

struct DisplayCard: View {
    @ObservedObject var ctl: ControlStore
    @State private var bright: Double?

    var body: some View {
        Card(title: "显示") {
            HStack(spacing: 16) {
                Toggle("暂停（黑屏）", isOn: Binding(get: { ctl.pause }, set: { ctl.setPause($0) }))
                    .toggleStyle(.switch).controlSize(.small)
                Divider().frame(height: 18)
                Toggle("亮度", isOn: Binding(get: { ctl.brightness != nil },
                                             set: { ctl.setBrightness($0 ? Int(bright ?? 60) : nil) }))
                    .toggleStyle(.checkbox)
                Slider(value: Binding(get: { bright ?? Double(ctl.brightness ?? 60) }, set: { bright = $0 }),
                       in: 5...100, step: 5) { editing in
                    if !editing, let b = bright { ctl.setBrightness(Int(b)); bright = nil }
                }
                .disabled(ctl.brightness == nil)
                Text(ctl.brightness == nil ? "不改" : "\(Int(bright ?? Double(ctl.brightness ?? 60)))")
                    .monospacedDigit().frame(width: 30, alignment: .trailing).foregroundStyle(.secondary)
            }
            .font(.system(size: 12))
        }
    }
}

// MARK: - 日志

struct LogSection: View {
    @ObservedObject var runner: Runner
    var onToggle: ((Bool) -> Void)? = nil
    @State private var open = false

    var body: some View {
        DisclosureGroup(isExpanded: $open) {
            VStack(alignment: .trailing, spacing: 6) {
                ScrollViewReader { sv in
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 1) {
                            ForEach(runner.log) { l in
                                Text(l.text).font(.system(size: 11, design: .monospaced))
                                    .textSelection(.enabled).id(l.id)
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(6)
                    }
                    .frame(height: 170)
                    .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.05)))
                    .onChange(of: runner.log.last?.id) { if let id = runner.log.last?.id { sv.scrollTo(id, anchor: .bottom) } }
                    .onAppear { if let id = runner.log.last?.id { sv.scrollTo(id, anchor: .bottom) } }
                }
                HStack {
                    Button("拷贝") {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(runner.log.map(\.text).joined(separator: "\n"), forType: .string)
                    }
                    Button("清空") { runner.clearLog() }
                }
                .controlSize(.small)
            }
            .padding(.top, 6)
        } label: {
            HStack {
                Text("日志").font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
                if let last = runner.log.last, !open {
                    Text(last.text).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                        .lineLimit(1).truncationMode(.tail)
                }
            }
            .contentShape(Rectangle())
            .onTapGesture { withAnimation(.easeInOut(duration: 0.15)) { open.toggle() } }
        }
        .onChange(of: open) { onToggle?(open) }
    }
}
