// 桥接进程：启动前查冲突、按字节分行读输出、解析 DIVOOM 状态行、SIGINT 优雅停止（超时兜底）。
import Foundation
import Darwin

// MARK: - 按字节分行

/// 把管道里的字节流切成整行：跨块拼接、不截断，EOF 时吐出最后半行。
final class LineSplitter {
    private var buf = Data()
    /// 单行上限只防失控（正常预览行约 1 KB）；超过就整行丢弃并报告，绝不截半行。
    let maxLine: Int
    private var dropping = false
    var onLine: (Data) -> Void = { _ in }
    var onOverflow: (Int) -> Void = { _ in }

    init(maxLine: Int = 16 << 20) { self.maxLine = maxLine }

    func feed(_ chunk: Data) {
        var rest = chunk[...]
        while let nl = rest.firstIndex(of: 0x0A) {
            let part = rest[rest.startIndex..<nl]
            if dropping || buf.count + part.count > maxLine {
                dropping = false
                onOverflow(buf.count + part.count)
                buf.removeAll(keepingCapacity: false)
            } else if buf.isEmpty {
                onLine(Data(part))
            } else {
                buf.append(part)
                onLine(buf)
                buf.removeAll(keepingCapacity: true)
            }
            rest = rest[rest.index(after: nl)...]
        }
        guard !rest.isEmpty else { return }
        if dropping { return }
        buf.append(rest)
        if buf.count > maxLine { dropping = true }
    }

    func finish() {
        if dropping { onOverflow(buf.count) }
        else if !buf.isEmpty { onLine(buf) }
        buf.removeAll()
        dropping = false
    }
}

// MARK: - 实时状态（只显示桥接真实上报的值）

/// DIVOOM 行：`DIVOOM {json}`，字段按增量合并。
enum StatusLine {
    static let prefix = Data("DIVOOM ".utf8)

    /// 不是 DIVOOM 行返回 nil；是但 JSON 坏了返回空字典（同样不进日志）。
    static func parse(_ line: Data) -> [String: Any]? {
        guard line.starts(with: prefix) else { return nil }
        let body = line.dropFirst(prefix.count)
        return (try? JSONSerialization.jsonObject(with: body)) as? [String: Any] ?? [:]
    }

    /// base64 的 16×16 RGB，必须正好 768 字节
    static func frame(_ v: Any?) -> Data? {
        guard let s = v as? String, let d = Data(base64Encoded: s), d.count == 768 else { return nil }
        return d
    }
}

final class FrameStore: ObservableObject {
    @Published var frame: Data?
}

final class LiveStatus: ObservableObject {
    @Published private(set) var state: String?
    @Published private(set) var audio: String?
    @Published private(set) var scene: String?
    @Published private(set) var fps: Double?
    @Published private(set) var ms: Double?
    @Published private(set) var reported = false     // 本次运行收到过 DIVOOM 行
    let frames = FrameStore()
    var onStateChange: (String?, String?) -> Void = { _, _ in }

    func merge(_ o: [String: Any]) {
        if let v = o["state"] as? String, v != state { let old = state; state = v; onStateChange(old, v) }
        if let v = o["audio"] as? String, v != audio { audio = v }
        if let v = o["scene"] as? String, v != scene { scene = v }
        if let v = (o["fps"] as? NSNumber)?.doubleValue, v.isFinite, v != fps { fps = v }
        if let v = (o["ms"] as? NSNumber)?.doubleValue, v.isFinite, v != ms { ms = v }
        if let f = StatusLine.frame(o["frame"]) { frames.frame = f }
        if !reported { reported = true }
    }

    func reset() {
        state = nil; audio = nil; scene = nil; fps = nil; ms = nil
        reported = false
        frames.frame = nil
    }
}

// MARK: - 冲突检测

struct Conflict: CustomStringConvertible {
    let pid: Int32
    let what: String
    var description: String { "\(what)（PID \(pid)）" }
}

enum ConflictScanner {
    /// 本项目里已经在跑的 ledfx_bridge.py / dance.py / LedFx（不论是谁启动的）。
    static func scan(projectDir: String, excluding: Set<Int32> = []) -> [Conflict] {
        let root = canon(projectDir)
        var pids = [pid_t](repeating: 0, count: 16384)
        let n = Int(proc_listallpids(&pids, Int32(pids.count * MemoryLayout<pid_t>.size)))
        var out: [Conflict] = []
        for pid in pids.prefix(max(0, n)) where pid > 0 && pid != getpid() && !excluding.contains(pid) {
            guard let argv = arguments(of: pid), let exe = argv.first else { continue }
            if let c = classify(argv: argv, exe: exe, cwd: { cwd(of: pid) }, root: root) {
                out.append(Conflict(pid: pid, what: c))
            }
        }
        return out
    }

    /// 纯函数，自测可直接调。
    static func classify(argv: [String], exe: String, cwd: () -> String?, root: String) -> String? {
        let base = (exe as NSString).lastPathComponent.lowercased()
        // LedFx：参数里有 -c <项目>/ledfx_config
        if argv.contains(where: { ($0 as NSString).lastPathComponent == "ledfx" }),
           argv.contains(where: { canon($0) == root + "/ledfx_config" }) {
            return "本项目的 LedFx"
        }
        guard base.hasPrefix("python") else { return nil }
        // python [选项…] 脚本：取第一个不以 - 开头的参数
        guard let script = argv.dropFirst().first(where: { !$0.hasPrefix("-") }) else { return nil }
        let name = (script as NSString).lastPathComponent
        guard name == "ledfx_bridge.py" || name == "dance.py" else { return nil }
        let full: String
        if script.hasPrefix("/") { full = script }
        else if let d = cwd() { full = d + "/" + script }
        else { return nil }
        // 发布版里脚本是指向 .app 的软链：解开软链前的路径也算本项目
        let mine = root + "/" + name
        return canon(full) == mine || canon((full as NSString).deletingLastPathComponent) + "/" + name == mine
            ? name : nil
    }

    static func canon(_ p: String) -> String {
        ((p as NSString).standardizingPath as NSString).resolvingSymlinksInPath
    }

    static func arguments(of pid: pid_t) -> [String]? {
        var mib: [Int32] = [CTL_KERN, KERN_PROCARGS2, pid]
        var size = 0
        guard sysctl(&mib, 3, nil, &size, nil, 0) == 0, size > 4 else { return nil }
        var buf = [UInt8](repeating: 0, count: size)
        guard sysctl(&mib, 3, &buf, &size, nil, 0) == 0, size > 4 else { return nil }
        let argc = Int(buf.withUnsafeBytes { $0.load(as: Int32.self) })
        var i = 4
        while i < size && buf[i] != 0 { i += 1 }        // 可执行文件路径
        while i < size && buf[i] == 0 { i += 1 }        // 对齐填充
        var args: [String] = []
        while args.count < argc && i < size {
            let s = i
            while i < size && buf[i] != 0 { i += 1 }
            args.append(String(decoding: buf[s..<i], as: UTF8.self))
            i += 1
        }
        return args.isEmpty ? nil : args
    }

    static func cwd(of pid: pid_t) -> String? {
        var info = proc_vnodepathinfo()
        let sz = Int32(MemoryLayout<proc_vnodepathinfo>.size)
        guard proc_pidinfo(pid, PROC_PIDVNODEPATHINFO, 0, &info, sz) == sz else { return nil }
        let p = withUnsafePointer(to: &info.pvi_cdir.vip_path) {
            $0.withMemoryRebound(to: CChar.self, capacity: Int(MAXPATHLEN)) { String(cString: $0) }
        }
        return p.isEmpty ? nil : p
    }
}

// MARK: - 进程管理

enum Phase: Equatable { case idle, checking, running, stopping }
enum BridgeKind: Equatable {
    case ledfx, dance
    static func of(_ pet: String) -> BridgeKind { pet == "ledfx" ? .ledfx : .dance }
}

struct LogLine: Identifiable { let id: Int; let text: String }
struct Notice: Equatable { let text: String; let isError: Bool }

final class Runner: ObservableObject {
    static let shared = Runner()

    @Published private(set) var phase: Phase = .idle
    @Published private(set) var kind: BridgeKind?
    @Published private(set) var log: [LogLine] = []
    @Published var notice: Notice?
    @Published private(set) var startedLatency: String?
    let live = LiveStatus()

    /// 停止兜底：SIGINT 后等多久发 SIGTERM，再等多久 SIGKILL（自测会调短）
    var interruptTimeout: TimeInterval = 15
    var terminateTimeout: TimeInterval = 6
    var logLimit = 600

    private var proc: Process?
    private var pid: Int32 = 0
    private var startedPet: String?
    private var pendingPet: String?          // 换模式：等旧的退干净再启这个
    private var cancelCheck = false
    private var waiters: [() -> Void] = []
    private var escalation: [DispatchWorkItem] = []
    private var nextLogID = 0
    private var generation = 0               // 每次启动 +1；旧进程晚到的状态行不再合并
    private let ioQueue = DispatchQueue(label: "divoom.studio.io")

    init() {
        live.onStateChange = { [weak self] old, new in
            guard let self, let new else { return }
            self.append("· 状态：\(Labels.state(old)) → \(Labels.state(new))")
        }
    }

    var isBusy: Bool { phase != .idle }
    var runningPet: String? { startedPet }

    // MARK: 日志
    func append(_ s: String) {
        log.append(LogLine(id: nextLogID, text: s))
        nextLogID += 1
        if log.count > logLimit { log.removeFirst(log.count - logLimit) }
    }
    func clearLog() { log.removeAll() }

    // MARK: 启动
    /// 启动对应模式；本项目已有桥接/LedFx 在跑就拒绝，并明确提示。
    func start(latency: String) {
        guard phase == .idle else { return }
        phase = .checking
        cancelCheck = false
        notice = nil
        let dir = Paths.projectDir
        DispatchQueue.global(qos: .userInitiated).async {
            let conflicts = ConflictScanner.scan(projectDir: dir)
            DispatchQueue.main.async {
                guard self.phase == .checking else { return }
                if self.cancelCheck {
                    self.phase = .idle
                    self.fireWaiters()
                    return
                }
                if !conflicts.isEmpty {
                    let list = conflicts.map(\.description).joined(separator: "、")
                    let msg = "本项目已有旧桥接在运行：\(list)。为免抢蓝牙和端口，已拒绝启动；请先在原来的面板或终端里停止它。"
                    self.phase = .idle
                    self.notice = Notice(text: msg, isError: true)
                    self.append("✕ " + msg)
                    self.fireWaiters()
                    return
                }
                self.launch(pet: ControlStore.shared.pet, latency: latency)
            }
        }
    }

    private func launch(pet: String, latency: String) {
        if let e = Paths.setupError {
            phase = .idle
            notice = Notice(text: e, isError: true)
            append("✕ " + e)
            fireWaiters()
            return
        }
        let k = BridgeKind.of(pet)
        let dir = Paths.projectDir
        let p = Process()
        p.executableURL = URL(fileURLWithPath: dir + (k == .ledfx ? "/.venv-ledfx/bin/python" : "/.venv/bin/python"))
        p.arguments = k == .ledfx
            ? ["-I", "-u", "ledfx_bridge.py", "--latency", latency]
            : ["-I", "-u", "dance.py", "--pet", pet]
        p.currentDirectoryURL = URL(fileURLWithPath: dir)
        var env = ProcessInfo.processInfo.environment
        env["DIVOOM_PANEL"] = "1"
        env["DIVOOM_DISCOVER"] = "1"                  // 没配地址就自动找附近的音箱
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        p.environment = env
        p.standardInput = FileHandle.nullDevice
        // stdout / stderr 分开两根管道，避免大行在管道里交错
        let out = Pipe(), err = Pipe()
        p.standardOutput = out
        p.standardError = err
        generation += 1
        attach(out, parseStatus: true, gen: generation)
        attach(err, parseStatus: false, gen: generation)
        p.terminationHandler = { [weak self] pr in
            let code = pr.terminationStatus, signaled = pr.terminationReason == .uncaughtSignal
            DispatchQueue.main.async { self?.didExit(pr, code: code, signaled: signaled) }
        }
        do {
            try p.run()
        } catch {
            out.fileHandleForReading.readabilityHandler = nil
            err.fileHandleForReading.readabilityHandler = nil
            phase = .idle
            notice = Notice(text: "启动失败：\(error.localizedDescription)", isError: true)
            append("✕ 启动失败：\(error.localizedDescription)")
            fireWaiters()
            return
        }
        proc = p
        pid = p.processIdentifier
        kind = k
        startedPet = pet
        startedLatency = k == .ledfx ? latency : nil
        phase = .running
        live.reset()
        append(k == .ledfx ? "—— 启动 LedFx 桥接（\(latency == "low" ? "低延迟" : "均衡")）——"
                           : "—— 启动 dance.py（\(Labels.pet(pet))）——")
    }

    private func attach(_ pipe: Pipe, parseStatus: Bool, gen: Int) {
        let sp = LineSplitter()
        sp.onLine = { [weak self] line in
            if parseStatus, let o = StatusLine.parse(line) {          // 状态 / 预览行：合并，不进日志
                guard !o.isEmpty else { return }
                DispatchQueue.main.async {
                    guard let self, self.generation == gen, self.proc != nil else { return }
                    self.live.merge(o)
                }
                return
            }
            var d = line
            if d.last == 0x0D { d.removeLast() }
            let s = String(decoding: d, as: UTF8.self)
            DispatchQueue.main.async { self?.append(s) }
        }
        sp.onOverflow = { [weak self] n in
            DispatchQueue.main.async { self?.append("（一行输出超过 \(n) 字节，已整行丢弃）") }
        }
        let q = ioQueue
        pipe.fileHandleForReading.readabilityHandler = { h in
            let d = h.availableData
            q.sync {
                if d.isEmpty {
                    sp.finish()
                    h.readabilityHandler = nil
                } else {
                    sp.feed(d)
                }
            }
        }
    }

    private func didExit(_ p: Process, code: Int32, signaled: Bool) {
        guard p === proc else { return }
        escalation.forEach { $0.cancel() }
        escalation.removeAll()
        proc = nil
        pid = 0
        kind = nil
        startedPet = nil
        startedLatency = nil
        phase = .idle
        live.reset()
        append(signaled ? "—— 已退出（被信号 \(code) 结束）——" : "—— 已退出（代码 \(code)）——")
        fireWaiters()
        if let next = pendingPet {
            pendingPet = nil
            guard ControlStore.shared.setPet(next) else {
                petWriteFailed(next)
                return
            }
            start(latency: Settings.shared.latency)
        }
    }

    private func petWriteFailed(_ pet: String) {
        let why = ControlStore.shared.lastError ?? "写 control.json 失败"
        let msg = "没能切换到\(Labels.pet(pet))：\(why)"
        notice = Notice(text: msg, isError: true)
        append("✕ " + msg)
    }

    private func fireWaiters() {
        let w = waiters
        waiters.removeAll()
        w.forEach { $0() }
    }

    // MARK: 停止
    /// 只给桥接 PID 发 SIGINT，等它自己收尾；超时再 SIGTERM，最后 SIGKILL。完成后回调（主线程）。
    func stop(_ done: (() -> Void)? = nil) {
        if let done { waiters.append(done) }
        switch phase {
        case .idle:
            fireWaiters()
        case .checking:
            cancelCheck = true
        case .stopping:
            break
        case .running:
            guard pid > 0 else { return }
            phase = .stopping
            let target = pid
            append("—— 正在停止（已发 SIGINT，等待收尾）——")
            kill(target, SIGINT)
            let term = DispatchWorkItem { [weak self] in
                guard let self, self.pid == target else { return }
                self.append("—— \(Int(self.interruptTimeout)) 秒未退出，发 SIGTERM ——")
                kill(target, SIGTERM)
            }
            let killItem = DispatchWorkItem { [weak self] in
                guard let self, self.pid == target else { return }
                self.append("—— 仍未退出，强制结束（SIGKILL）——")
                kill(target, SIGKILL)
            }
            escalation = [term, killItem]
            DispatchQueue.main.asyncAfter(deadline: .now() + interruptTimeout, execute: term)
            DispatchQueue.main.asyncAfter(deadline: .now() + interruptTimeout + terminateTimeout, execute: killItem)
        }
    }

    /// 换角色：同一种桥接只改 control.json（热切换）；LedFx ↔ 角色之间自动停旧的、等退干净再启新的。
    /// control.json 写不进去就什么都不动（不停旧的、不切换）。
    /// 换引擎的停止途中再改：以最后一次选择为准（改回原来的也会重新启动）；显式点了停止则不再自动启动。
    func switchPet(_ pet: String) {
        guard ControlStore.shared.setPet(pet) else {
            petWriteFailed(pet)
            return
        }
        switch phase {
        case .running:
            guard let cur = startedPet else { return }
            if BridgeKind.of(cur) != BridgeKind.of(pet) {
                pendingPet = pet
                append("—— 切换到\(Labels.pet(pet))：先停止当前桥接 ——")
                stop()
            } else if cur != pet {
                startedPet = pet                 // 同引擎热切换成功：状态标签跟着变
                append("—— 已热切换到\(Labels.pet(pet)) ——")
            }
        case .stopping:
            guard pendingPet != nil else { return }
            pendingPet = pet
            append("—— 改选\(Labels.pet(pet))：当前桥接收尾后启动 ——")
        case .idle, .checking:
            break
        }
    }

    func toggle() {
        switch phase {
        case .idle: start(latency: Settings.shared.latency)
        case .running, .checking: pendingPet = nil; stop()
        case .stopping: pendingPet = nil
        }
    }

    /// 退出程序前：取消待启动，停掉桥接，完成后回调。
    func shutdown(_ done: @escaping () -> Void) {
        pendingPet = nil
        stop(done)
    }

    /// 只给 --snapshot 离屏截图用：不起进程、不查冲突，把界面摆成"该模式正在运行"。
    func simulateRunningForSnapshot(pet: String, latency: String) {
        guard phase == .idle, proc == nil else { return }
        let k = BridgeKind.of(pet)
        kind = k
        startedPet = pet
        startedLatency = k == .ledfx ? latency : nil
        phase = .running
        live.reset()
        append(k == .ledfx ? "—— 启动 LedFx 桥接（\(latency == "low" ? "低延迟" : "均衡")）——"
                           : "—— 启动 dance.py（\(Labels.pet(pet))）——")
    }
}

// MARK: - 中文标签

enum Labels {
    static func pet(_ p: String) -> String {
        ["ledfx": "LedFx 律动", "eyes": "大眼睛", "fox": "小狐狸", "block": "橙色方块"][p] ?? p
    }
    static func state(_ s: String?) -> String {
        guard let s else { return "—" }
        return ["connecting": "连接中", "connected": "已连接", "reconnecting": "重连中",
                "paused": "已暂停", "audio_error": "音频出错", "stopping": "停止中"][s] ?? s
    }
    static func audio(_ s: String?) -> String {
        guard let s else { return "—" }
        return ["active": "有声音", "silent": "静音", "error": "出错"][s] ?? s
    }
    static func scene(_ s: String?) -> String {
        guard let s else { return "—" }
        return ["music": "音乐律动", "eyes": "大眼睛", "clock": "时钟", "ai": "AI 任务", "auto": "自动"][s] ?? s
    }
    static func sceneOption(_ s: String) -> String {
        ["music": "音乐", "auto": "自动", "clock": "时钟"][s] ?? s
    }
}
