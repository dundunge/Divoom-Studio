// audiotap：用 ScreenCaptureKit 抓取 Mac 正在播放的系统声音，
// 混成单声道 float32（小端）、16000 Hz，持续写到 stdout，供 Python 读取分析。
// 首次运行需要在「系统设置 → 隐私与安全性 → 屏幕与系统录音」里授权运行它的 App。
import Foundation
import ScreenCaptureKit
import CoreMedia
import AVFoundation

let sampleRate = 16000

final class Tap: NSObject, SCStreamOutput, SCStreamDelegate {
    let out = FileHandle.standardOutput

    func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio, sb.isValid else { return }
        do {
            try sb.withAudioBufferList { abl, _ in
                // 系统给的是非交错 float32：每个声道一个 buffer。混成单声道。
                let buffers = Array(abl)
                guard let first = buffers.first, let p0 = first.mData else { return }
                let n = Int(first.mDataByteSize) / MemoryLayout<Float>.size
                var mono = [Float](repeating: 0, count: n)
                for b in buffers {
                    guard let p = b.mData else { continue }
                    let f = p.assumingMemoryBound(to: Float.self)
                    let m = min(n, Int(b.mDataByteSize) / MemoryLayout<Float>.size)
                    for i in 0..<m { mono[i] += f[i] }
                }
                _ = p0
                let k = Float(1) / Float(max(buffers.count, 1))
                for i in 0..<n { mono[i] *= k }
                mono.withUnsafeBytes { out.write(Data($0)) }
            }
        } catch {
            FileHandle.standardError.write("读取音频失败：\(error)\n".data(using: .utf8)!)
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        FileHandle.standardError.write("抓取停止：\(error)\n".data(using: .utf8)!)
        exit(2)
    }
}

let tap = Tap()
var streamRef: SCStream?

Task {
    do {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = content.displays.first else {
            FileHandle.standardError.write("没有找到显示器\n".data(using: .utf8)!); exit(1)
        }
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let cfg = SCStreamConfiguration()
        cfg.capturesAudio = true
        cfg.excludesCurrentProcessAudio = true
        cfg.sampleRate = sampleRate
        cfg.channelCount = 2
        // 画面只是 API 必需的，压到最小、最低帧率
        cfg.width = 2
        cfg.height = 2
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: 1)
        let s = SCStream(filter: filter, configuration: cfg, delegate: tap)
        try s.addStreamOutput(tap, type: .audio, sampleHandlerQueue: DispatchQueue(label: "audio"))
        try await s.startCapture()
        streamRef = s
        FileHandle.standardError.write("audiotap: 开始抓取系统声音（\(sampleRate) Hz 单声道 float32）\n".data(using: .utf8)!)
    } catch {
        FileHandle.standardError.write("启动失败：\(error)\n（多半是没有「屏幕与系统录音」权限）\n".data(using: .utf8)!)
        exit(1)
    }
}

signal(SIGPIPE, SIG_IGN)
signal(SIGINT) { _ in exit(0) }
RunLoop.main.run()
