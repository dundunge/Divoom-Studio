// 无界面自测：DivoomStudio --selftest
// 用 panel/build/ 下的临时假项目跑假桥接（真 Python 解释器 + 假脚本），不碰蓝牙、LedFx、音频和真 control.json。
import Foundation

enum SelfTest {
    private static var failures = 0
    private static var count = 0

    private static func check(_ ok: Bool, _ name: String) {
        count += 1
        if !ok { failures += 1 }
        print((ok ? "  ✓ " : "  ✗ ") + name)
    }

    private static func wait(_ timeout: TimeInterval, _ cond: () -> Bool) -> Bool {
        let end = Date().addingTimeInterval(timeout)
        while Date() < end {
            if cond() { return true }
            RunLoop.main.run(until: Date().addingTimeInterval(0.03))
        }
        return cond()
    }

    static func run() -> Bool {
        let realRoot = Paths.projectDir
        let fm = FileManager.default
        let dir = realRoot + "/panel/build/selftest-\(getpid())"
        try? fm.removeItem(atPath: dir)
        defer { try? fm.removeItem(atPath: dir) }
        try? fm.createDirectory(atPath: dir + "/.venv-ledfx/bin", withIntermediateDirectories: true)
        try? fm.createDirectory(atPath: dir + "/.venv/bin", withIntermediateDirectories: true)
        let py = ["\(realRoot)/.venv/bin/python", "/usr/bin/python3"].first { fm.isExecutableFile(atPath: $0) }!
        let realPy = ConflictScanner.canon(py)
        try? fm.createSymbolicLink(atPath: dir + "/.venv-ledfx/bin/python", withDestinationPath: realPy)
        try? fm.createSymbolicLink(atPath: dir + "/.venv/bin/python", withDestinationPath: realPy)
        try? fakeBridge.write(toFile: dir + "/ledfx_bridge.py", atomically: true, encoding: .utf8)
        try? fakeDance.write(toFile: dir + "/dance.py", atomically: true, encoding: .utf8)
        try? #"{"lead": 0.12, "pet": "ledfx", "pause": false, "future_key": {"a": [1, 2]}}"#
            .write(toFile: dir + "/control.json", atomically: true, encoding: .utf8)
        Paths.projectDir = dir                       // 之后的单例都指向假项目

        print("分行与状态解析")
        unitLines()
        print("control.json 保留未知字段")
        unitControl(dir)
        print("LedFx 参数与效果目录")
        unitLedFx()
        print("LedFx 会话切换")
        unitLedFxSession()
        print("冲突识别")
        unitConflict(dir)
        print("进程：启动 / 状态 / 冲突拒绝 / 优雅停止 / 超时兜底 / 换模式")
        processTests(dir)

        let others = ConflictScanner.scan(projectDir: realRoot)
        print("（只读）真实项目当前已有桥接/LedFx 进程数：\(others.count)")
        print(failures == 0 ? "全部通过（\(count) 项）" : "失败 \(failures) / \(count) 项")
        return failures == 0
    }

    // MARK: 单元

    static func unitLines() {
        var got: [Data] = []
        let sp = LineSplitter()
        sp.onLine = { got.append($0) }
        let frame = Data((0..<768).map { UInt8($0 % 256) })
        let line1 = "DIVOOM {\"state\":\"connected\",\"frame\":\"\(frame.base64EncodedString())\"}"
        let big = String(repeating: "中", count: 100_000)            // 300 KB，且多字节字符会被切在块边界
        let all = Data((line1 + "\n" + big + "\r\n" + "半行").utf8)
        var i = 0, step = 1
        while i < all.count {                                      // 1, 2, 3… 字节不等的块
            let j = min(all.count, i + step)
            sp.feed(all.subdata(in: i..<j))
            i = j; step = step % 997 + 7
        }
        check(got.count == 2, "跨块拼行：两整行，最后半行暂存")
        sp.finish()
        check(got.count == 3 && String(decoding: got[2], as: UTF8.self) == "半行", "EOF 吐出最后半行")
        check(got.count > 1 && String(decoding: got[1], as: UTF8.self) == big + "\r", "300 KB 大行不截断、多字节不乱码")
        let o = StatusLine.parse(got[0])
        check(StatusLine.frame(o?["frame"]) == frame, "预览帧 base64 → 768 字节")
        check(StatusLine.parse(Data("普通日志".utf8)) == nil, "普通行不是状态行")
        check(StatusLine.parse(Data("DIVOOM {坏".utf8))?.isEmpty == true, "坏 JSON 状态行也不进日志")
        check(StatusLine.frame(Data(count: 767).base64EncodedString()) == nil, "767 字节帧拒收")

        var drop: [Int] = []
        let small = LineSplitter(maxLine: 10)
        var ok: [String] = []
        small.onLine = { ok.append(String(decoding: $0, as: UTF8.self)) }
        small.onOverflow = { drop.append($0) }
        small.feed(Data("abc\n0123456789".utf8)); small.feed(Data("ABCDEF\nxyz\n".utf8))
        check(ok == ["abc", "xyz"] && drop.count == 1, "失控长行整行丢弃，不截半行")

        let live = LiveStatus()
        live.merge(["state": "connected", "audio": "active"])
        live.merge(["fps": 12.5])
        live.merge(["ms": 80, "scene": "clock"])
        check(live.state == "connected" && live.audio == "active" && live.fps == 12.5 && live.ms == 80
              && live.scene == "clock", "状态字段增量合并")
        live.reset()
        check(live.state == nil && live.fps == nil && live.frames.frame == nil, "退出后清空，不留假状态")
    }

    static func unitControl(_ dir: String) {
        let c = ControlStore(watch: false)
        check(c.pet == "ledfx" && c.pause == false && c.aiEnabled == false && c.scene == "music", "读取 + 默认值")
        c.setPause(true); c.setScene("clock"); c.setAI(true); c.setBrightness(40); c.setSens(1.234)
        var o = JSONFile.read(dir + "/control.json") ?? [:]
        check((o["lead"] as? Double) == 0.12, "lead 保留")
        check(((o["future_key"] as? [String: Any])?["a"] as? [Int]) == [1, 2], "未知嵌套字段保留")
        check(o["pause"] as? Bool == true && o["scene"] as? String == "clock" && o["ai_enabled"] as? Bool == true
              && o["brightness"] as? Int == 40 && o["sens"] as? Double == 1.23, "已知字段写入")
        c.setBrightness(nil)
        o = JSONFile.read(dir + "/control.json") ?? [:]
        check(o["brightness"] == nil && o["lead"] != nil, "亮度不改 = 删键，其余不动")
        try? "{坏".write(toFile: dir + "/control.json", atomically: true, encoding: .utf8)
        check(!c.set("pause", false), "文件坏了拒绝覆盖")
        check((try? String(contentsOfFile: dir + "/control.json", encoding: .utf8)) == "{坏", "坏文件原样保留")
        try? #"{"lead": 0.12, "pet": "ledfx", "pause": false}"#
            .write(toFile: dir + "/control.json", atomically: true, encoding: .utf8)
    }

    static func unitLedFx() {
        let n = EffectCatalog.normalized("equalizer2d", ["filtered": true, "bands": 16])
        check(n["filtered"] as? Bool == false && n["bands"] as? Int == 16, "equalizer2d 强制 filtered=false")
        check(EffectCatalog.normalized("noise2d", ["x": 1])["filtered"] == nil, "其它效果不加 filtered")
        let schema: [String: Any] = ["effects": [
            "equalizer2d": ["name": "Equalizer2d", "category": "Matrix",
                            "schema": ["properties": ["gradient": [:], "filtered": [:]]]],
            "noise2d": ["name": "Noise", "category": "Matrix", "schema": ["properties": [:]]],
            "bar": ["name": "Bar", "category": "Classic", "schema": ["properties": [:]]],
        ]]
        let list = EffectCatalog.parseSchema(schema)
        check(Set(list.map(\.id)) == ["equalizer2d", "noise2d"], "只列已安装的矩阵效果")
        check(list.first { $0.id == "equalizer2d" }?.keys.contains("gradient") == true, "从 schema 识别是否支持配色")
        check(EffectCatalog.palettes[0].css.hasPrefix("linear-gradient(90deg, rgb(255, 0, 0) 0%"), "配色写成 LedFx 渐变")
    }

    /// 旧会话的请求很快失败、新会话的请求挂着不回：旧响应不能把错误提示写到新会话上。
    static func unitLedFxSession() {
        let fd = socket(AF_INET, SOCK_STREAM, 0)             // 只 listen 不 accept：请求一直挂着
        defer { close(fd) }
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        let bound = withUnsafeMutablePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, len) == 0 && listen(fd, 8) == 0 && getsockname(fd, $0, &len) == 0
            }
        }
        guard bound else { check(false, "本机回环临时端口"); return }
        let port = UInt16(bigEndian: addr.sin_port)

        let fx = LedFxModel(runner: Runner())
        _ = wait(0.2) { false }                                  // 等初始 ready=false 投递完
        fx.base = URL(string: "http://127.0.0.1:9/api")!         // 旧会话：连接被拒，很快失败
        fx.setReady(true)
        fx.base = URL(string: "http://127.0.0.1:\(port)/api")!
        fx.setReady(false)
        fx.setReady(true)                                        // 新会话
        _ = wait(1.0) { fx.message != nil }
        check(fx.ready && fx.message == nil, "上一次会话晚到的失败响应不覆盖新会话")
        fx.setReady(false)
    }

    static func unitConflict(_ dir: String) {
        let root = ConflictScanner.canon(dir)
        func c(_ argv: [String], cwd: String?) -> String? {
            ConflictScanner.classify(argv: argv, exe: argv[0], cwd: { cwd }, root: root)
        }
        check(c(["/x/.venv-ledfx/bin/python", "-I", "-u", "ledfx_bridge.py"], cwd: dir) == "ledfx_bridge.py", "相对路径 + 本项目 cwd")
        check(c(["Python", "-I", "\(dir)/dance.py", "--pet", "eyes"], cwd: "/") == "dance.py", "绝对路径")
        check(c(["python3", "ledfx_bridge.py"], cwd: "/tmp") == nil, "别的目录的同名脚本不算")
        check(c(["/bin/zsh", "-c", "python ledfx_bridge.py"], cwd: dir) == nil, "命令行里只是提到脚本名不算")
        check(c(["python", "-c", "x", "ledfx_bridge.py"], cwd: dir) == nil, "python -c 的参数不误判")
        check(c(["/x/bin/python", "/x/bin/ledfx", "-c", "\(dir)/ledfx_config", "--offline"], cwd: "/") == "本项目的 LedFx",
              "本项目 LedFx")
    }

    // MARK: 进程

    static func processTests(_ dir: String) {
        let modeFile = dir + "/mode"
        func setMode(_ m: String) { try? m.write(toFile: modeFile, atomically: true, encoding: .utf8) }
        func logHas(_ r: Runner, _ s: String) -> Bool { r.log.contains { $0.text.contains(s) } }

        // A：启动 + 状态
        setMode("normal")
        let r = Runner()
        let fx = LedFxModel(runner: r)
        fx.base = URL(string: "http://127.0.0.1:9/api")!     // 自测不碰真实 LedFx
        r.start(latency: "low")
        check(wait(10) { r.live.state == "connected" && r.live.frames.frame != nil }, "启动后收到真实上报：已连接 + 预览帧")
        check(r.kind == .ledfx && r.live.fps != nil && r.live.ms == 82 && r.live.scene == "music", "fps / 推屏延时 / 场景")
        check(wait(5) { logHas(r, "args: --latency low panel=1") }, "传 --latency low 和 DIVOOM_PANEL=1")
        check(wait(5) { r.log.contains { $0.text.count == 300_000 } }, "30 万字符普通行完整进日志")
        check(wait(5) { logHas(r, "stderr-line") }, "stderr 也进日志")
        check(!r.log.contains { $0.text.hasPrefix("DIVOOM") }, "状态/预览行不进日志")
        check(wait(3) { fx.ready }, "就绪判断：LedFx 桥接已连接才允许调 REST")

        // B：冲突拒绝
        let found = ConflictScanner.scan(projectDir: dir)
        check(found.contains { $0.what == "ledfx_bridge.py" }, "扫描到本项目正在跑的桥接")
        let r2 = Runner()
        r2.start(latency: "balanced")
        check(wait(5) { r2.phase == .idle && r2.notice?.isError == true }, "已有桥接时拒绝冲突启动")
        check(r2.notice?.text.contains("已拒绝启动") == true, "提示文案明确")

        // C：优雅停止
        var done = false
        let t0 = Date()
        r.stop { done = true }
        check(r.phase == .stopping, "停止中状态")
        check(wait(8) { done && r.phase == .idle }, "SIGINT 后等进程自己退出再回调")
        check(Date().timeIntervalSince(t0) < r.interruptTimeout, "没有走到超时兜底")
        check(logHas(r, "graceful-exit") && logHas(r, "已退出（代码 0）"), "桥接走了自己的收尾")
        check(r.live.state == nil && r.live.frames.frame == nil && !fx.ready, "退出后状态清空、REST 关闭")

        // D：SIGINT 被忽略 → SIGTERM
        setMode("ignore_int")
        r.interruptTimeout = 1; r.terminateTimeout = 1
        r.start(latency: "balanced")
        check(wait(10) { r.live.state == "connected" }, "（忽略 SIGINT 的假桥接）启动")
        done = false
        r.stop { done = true }
        check(wait(6) { done }, "超时后发 SIGTERM 兜底")
        check(logHas(r, "发 SIGTERM") && logHas(r, "被信号 15 结束"), "日志写明兜底")

        // E：连 SIGTERM 也忽略 → SIGKILL
        setMode("ignore_all")
        r.start(latency: "balanced")
        check(wait(10) { r.live.state == "connected" }, "（全忽略的假桥接）启动")
        done = false
        r.stop { done = true }
        check(wait(8) { done }, "最后 SIGKILL")
        check(logHas(r, "SIGKILL") && logHas(r, "被信号 9 结束"), "日志写明强制结束")

        // F：换模式自动停启
        setMode("normal")
        r.interruptTimeout = 15; r.terminateTimeout = 6
        ControlStore.shared.setPet("ledfx")
        r.start(latency: "balanced")
        check(wait(10) { r.live.state == "connected" }, "LedFx 模式启动")
        r.switchPet("eyes")
        check(wait(12) { r.kind == .dance && r.phase == .running }, "切到大眼睛：等旧桥接退出后自动启动 dance.py")
        check(wait(5) { logHas(r, "dance-args: --pet eyes panel=1") }, "dance.py 参数与环境")
        check(JSONFile.read(dir + "/control.json")?["pet"] as? String == "eyes"
              && JSONFile.read(dir + "/control.json")?["lead"] != nil, "control.json 改 pet，lead 仍在")
        r.switchPet("block")
        check(r.kind == .dance && r.phase == .running, "同类角色只热切换，不重启")
        check(r.runningPet == "block", "热切换成功：运行中的角色标签跟着变")
        r.switchPet("fox")
        check(r.runningPet == "fox" && logHas(r, "已热切换到小狐狸"), "大眼睛 → 方块 → 小狐狸 连续热切换")

        // F2：control.json 写不进去 → 不停旧的、不切换
        let ctlPath = dir + "/control.json"
        let goodCtl = (try? String(contentsOfFile: ctlPath, encoding: .utf8)) ?? "{}"
        try? "{坏".write(toFile: ctlPath, atomically: true, encoding: .utf8)
        r.notice = nil
        r.switchPet("ledfx")
        check(r.phase == .running && r.kind == .dance && r.runningPet == "fox" && ControlStore.shared.pet == "fox",
              "写 control.json 失败：不停旧桥接、不切换")
        check(r.notice?.isError == true && r.notice?.text.contains("没能切换") == true, "写失败明确提示")
        try? goodCtl.write(toFile: ctlPath, atomically: true, encoding: .utf8)
        r.notice = nil

        // F3：换引擎的停止途中又改回原来的角色 → 收尾后按最终选择重新启动
        let foxStarts = r.log.filter { $0.text.contains("dance-args: --pet fox") }.count
        r.switchPet("ledfx")
        check(r.phase == .stopping, "换到 LedFx：先停 dance.py")
        r.switchPet("fox")
        check(wait(12) { r.phase == .running && r.kind == .dance && r.runningPet == "fox" },
              "停止途中改回小狐狸：收尾后重新启动最终选择")
        check(wait(5) { r.log.filter { $0.text.contains("dance-args: --pet fox") }.count > foxStarts },
              "确实重新起了 dance.py --pet fox")

        // G：退出程序前的收尾
        done = false
        r.shutdown { done = true }
        check(wait(8) { done && r.phase == .idle }, "退出：等桥接收尾后回调")
        check(ConflictScanner.scan(projectDir: dir).isEmpty, "没有残留进程")

        // H：显式点停止后，停止途中再换模式 → 不自动启动
        r.start(latency: "balanced")
        check(wait(10) { r.phase == .running && r.kind == .dance }, "（再启动 dance.py）")
        r.toggle()
        check(r.phase == .stopping, "显式停止")
        r.switchPet("ledfx")
        check(wait(8) { r.phase == .idle }, "显式停止：进程退出")
        check(!wait(1.5) { r.phase != .idle } && r.kind == nil, "显式停止后换模式不自动重启")
        check(ControlStore.shared.pet == "ledfx", "模式选择照样写进 control.json")
        check(ConflictScanner.scan(projectDir: dir).isEmpty, "没有残留进程")
    }

    // MARK: 假脚本

    static let fakeBridge = #"""
    import base64, json, os, signal, sys, time
    mode = open("mode").read().strip() if os.path.exists("mode") else "normal"
    if mode in ("ignore_int", "ignore_all"):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    if mode == "ignore_all":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print("args:", " ".join(sys.argv[1:]), "panel=" + os.environ.get("DIVOOM_PANEL", ""), flush=True)

    def emit(o, split=False):
        s = "DIVOOM " + json.dumps(o) + "\n"
        if split:
            h = len(s) // 2
            sys.stdout.write(s[:h]); sys.stdout.flush(); time.sleep(0.15)
            s = s[h:]
        sys.stdout.write(s); sys.stdout.flush()

    emit({"state": "connecting", "audio": "silent"})
    frame = bytes((i * 7) % 256 for i in range(768))
    emit({"state": "connected", "audio": "active", "scene": "music", "fps": 11.5, "ms": 82.0,
          "frame": base64.b64encode(frame).decode()}, split=True)
    print("x" * 300000, flush=True)
    sys.stderr.write("stderr-line\n"); sys.stderr.flush()
    try:
        while True:
            emit({"fps": 11.0}); time.sleep(0.2)
    except KeyboardInterrupt:
        emit({"state": "stopping"})
        print("graceful-exit", flush=True)
        time.sleep(0.4)
    """#

    static let fakeDance = #"""
    import os, sys, time
    print("dance-args:", " ".join(sys.argv[1:]), "panel=" + os.environ.get("DIVOOM_PANEL", ""), flush=True)
    try:
        while True:
            time.sleep(0.2)
    except KeyboardInterrupt:
        print("dance stopped", flush=True)
    """#
}

// MARK: - 离屏截图（不开窗口）：DivoomStudio --snapshot out.png
import AppKit
import SwiftUI

extension SelfTest {
    static func snapshot(_ out: String) -> Bool {
        let fm = FileManager.default
        let dir = Paths.projectDir + "/panel/build/snapshot-\(getpid())"
        try? fm.createDirectory(atPath: dir, withIntermediateDirectories: true)
        defer { try? fm.removeItem(atPath: dir) }
        try? #"{"pet": "ledfx", "scene": "music", "brightness": 60}"#
            .write(toFile: dir + "/control.json", atomically: true, encoding: .utf8)
        Paths.projectDir = dir
        _ = NSApplication.shared
        // 自洽的"LedFx 律动正在运行"：只在这里注入假状态，不联网、不起进程
        let palette = EffectCatalog.palettes[0]
        let fx = LedFxModel.shared
        let installed = ["equalizer2d", "waterfall2d", "noise2d", "plasma2d", "soap2d", "flame2d", "digitalrain2d"]
            .map { EffectInfo(id: $0, name: EffectCatalog.label($0), category: "Matrix", keys: ["gradient"]) }
        fx.simulateForSnapshot(installed: installed, type: "equalizer2d",
                               config: EffectCatalog.normalized("equalizer2d", ["gradient": palette.css]))
        Runner.shared.simulateRunningForSnapshot(pet: "ledfx", latency: Settings.shared.latency)
        // 当前效果"频谱柱"的一帧：16 根柱子，按所选配色从左到右着色
        var px = [UInt8](repeating: 0, count: 768)
        let stops = palette.stops
        for x in 0..<16 {
            let h = [3, 6, 9, 12, 14, 11, 8, 10, 13, 15, 12, 9, 7, 5, 8, 4][x]
            let c = stops[x * (stops.count - 1) / 15]
            for y in (16 - h)..<16 {
                let i = (y * 16 + x) * 3
                px[i] = UInt8(c.r); px[i + 1] = UInt8(c.g); px[i + 2] = UInt8(c.b)
            }
        }
        Runner.shared.live.merge(["state": "connected", "audio": "active", "scene": "music", "fps": 11.6, "ms": 84,
                                  "frame": Data(px).base64EncodedString()])
        RunLoop.main.run(until: Date().addingTimeInterval(0.1))      // 让就绪状态投递完（离线，不会发请求）
        guard Runner.shared.phase == .running, fx.ready, !fx.quickInstalled.isEmpty, fx.supportsPalette else {
            print("快照状态不自洽"); return false
        }
        let host = NSHostingView(rootView: ContentView().background(Color(nsColor: .windowBackgroundColor)).environment(\.colorScheme, .dark))
        host.appearance = NSAppearance(named: .darkAqua)
        host.frame = CGRect(origin: .zero, size: host.fittingSize)
        host.layoutSubtreeIfNeeded()
        RunLoop.main.run(until: Date().addingTimeInterval(0.3))
        host.frame = CGRect(origin: .zero, size: host.fittingSize)
        host.layoutSubtreeIfNeeded()
        guard let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return false }
        host.cacheDisplay(in: host.bounds, to: rep)
        guard let png = rep.representation(using: .png, properties: [:]) else { return false }
        return (try? png.write(to: URL(fileURLWithPath: out))) != nil
    }
}
