"""离线集成验收：假 LedFx（aiohttp.web，本机回环随机端口）+ 本机临时 UDP 端口收 DDP，
跑真的 ledfx_bridge.run(--wav --no-ble --seconds 1.5)，验证：收到 PCM、DDP 画面进了预览、
收尾先关效果（回读确认）再停推流。所有路径都指到临时目录，不碰 8888 / 4048、真机和真实服务。

    .venv-ledfx/bin/python -IB tools/smoke_offline.py      # 通过退出码 0，失败 1
"""
import asyncio
import base64
import os
import socket
import sys
import tempfile
import time

import numpy as np
from aiohttp import WSMsgType, web

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import ledfx_bridge as b  # noqa: E402
from bridge_hooks import HookProxy  # noqa: E402
from bridge_proc import OwnerRecord  # noqa: E402

WEB_IDX = 7
WEB_NAME = f"WEB AUDIO: {b.CLIENT}"
MIC = (0, "Core Audio: MacBook 麦克风")


class FakeLedFx:
    """只实现桥接用到的端点，回包结构照 ledfx/api 源码。"""

    def __init__(self, ddp_port):
        self.ddp_port = ddp_port
        self.effect = {}
        self.clients = set()                      # 推流中的网页音频 client
        self.active = MIC
        self.events = []                          # (时间, 事件)
        self.pcm_bytes = self.pcm_msgs = self.ddp_sent = 0
        self.pcm_peak = 0
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def log(self, what):
        self.events.append((time.monotonic(), what))

    def devices(self):
        d = {str(MIC[0]): MIC[1]}
        if b.CLIENT in self.clients:
            d[str(WEB_IDX)] = WEB_NAME
        return d

    def virtual(self):
        return {"config": {"name": "Divoom", "rows": 16}, "id": "divoom", "is_device": "divoom",
                "auto_generated": False, "segments": [["divoom", 0, 255, False]], "pixel_count": 256,
                "active": bool(self.effect), "streaming": False, "last_effect": None,
                "effect": dict(self.effect)}

    async def get_devices(self, req):
        return web.json_response({"status": "success", "devices": {"divoom": {
            "config": {"name": "Divoom", "ip_address": "127.0.0.1", "pixel_count": 256,
                       "port": self.ddp_port}, "id": "divoom", "type": "ddp", "online": True,
            "virtuals": ["divoom"], "active_virtuals": []}}})

    async def get_virtual(self, req):
        self.log("GET virtual")
        return web.json_response({"status": "success", "divoom": self.virtual()})

    async def post_effect(self, req):
        body = await req.json()
        self.effect = {"config": body.get("config") or {}, "name": body["type"], "type": body["type"]}
        self.log("POST effect")
        return web.json_response({"status": "success", "effect": dict(self.effect)})

    async def delete_effect(self, req):
        self.effect = {}
        self.log("DELETE effect")
        return web.json_response({"status": "success", "effect": {}})

    async def get_audio(self, req):
        return web.json_response({"active_device_index": self.active[0],
                                  "active_device_name": self.active[1], "devices": self.devices()})

    async def put_audio(self, req):
        idx = (await req.json()).get("audio_device")
        name = self.devices().get(str(idx))
        if name is None:
            return web.json_response({"status": "failed", "payload": {
                "type": "error", "reason": f"Invalid device index [{idx}]"}})
        self.active = (idx, name)
        self.log(f"PUT audio {idx}")
        return web.json_response({"status": "success"})

    async def websocket(self, req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        self.log("ws open")
        async for msg in ws:                      # LedFx 对 audio_stream_* 不回包
            if msg.type != WSMsgType.TEXT:
                continue
            m = msg.json()
            kind = m.get("type")
            if kind == "audio_stream_start":
                self.clients.add(m.get("client"))
                self.log("stream start")
            elif kind == "audio_stream_stop":
                self.clients.discard(m.get("client"))
                self.log("stream stop")
            elif kind == "audio_stream_data_v2":
                pcm = np.frombuffer(base64.b64decode(m["data"]), "<i2")
                self.pcm_msgs += 1
                self.pcm_bytes += pcm.nbytes
                self.pcm_peak = max(self.pcm_peak, int(np.abs(pcm).max(initial=0)))
                if self.effect and self.active == (WEB_IDX, WEB_NAME) and self.pcm_msgs % 4 == 0:
                    self.send_ddp(int(np.abs(pcm).mean()) % 256)
        self.clients.discard(b.CLIENT)
        self.log("ws closed")
        return ws

    def send_ddp(self, level):
        px = b"".join(bytes(((level + k) % 256, k % 256, 255 - level)) for k in range(256))
        hdr = bytes([0x41, self.ddp_sent & 0x0F, 1, 1]) + (0).to_bytes(4, "big") + len(px).to_bytes(2, "big")
        self.udp.sendto(hdr + px, ("127.0.0.1", self.ddp_port))
        self.ddp_sent += 1

    def app(self):
        a = web.Application()
        a.add_routes([web.get("/api/info", lambda r: web.json_response({"version": "fake"})),
                      web.get("/api/devices", self.get_devices),
                      web.get("/api/virtuals/divoom", self.get_virtual),
                      web.post("/api/virtuals/divoom/effects", self.post_effect),
                      web.delete("/api/virtuals/divoom/effects", self.delete_effect),
                      web.get("/api/audio/devices", self.get_audio),
                      web.put("/api/audio/devices", self.put_audio),
                      web.get("/api/websocket", self.websocket)])
        return a


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def isolate(tmp, http_port, ddp_port):
    cfg = os.path.join(tmp, "ledfx_config")
    os.makedirs(cfg)
    for name, val in {"API": f"http://127.0.0.1:{http_port}/api",
                      "WS": f"ws://127.0.0.1:{http_port}/api/websocket",
                      "DDP_PORT": ddp_port, "HERE": tmp, "CFG_DIR": cfg,
                      "CONTROL": os.path.join(tmp, "control.json"),
                      "LAST_EFFECT": os.path.join(cfg, "divoom_last_effect.json"),
                      "BRIDGE_LOG": os.path.join(cfg, "bridge.log"),
                      "LEDFX_LOG": os.path.join(cfg, "ledfx.log"),
                      "LOCK": os.path.join(cfg, "bridge.lock"),
                      "OWNER": OwnerRecord(os.path.join(cfg, "ledfx.owner.json"))}.items():
        setattr(b, name, val)

    async def no_launch():                        # 假 LedFx 已在跑：不拉起、不接管
        return None
    b.launch_ledfx = no_launch


async def main(tmp):
    ddp_port = free_udp_port()
    fake = FakeLedFx(ddp_port)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    runner = web.AppRunner(fake.app(), access_log=None)
    await runner.setup()
    await web.SockSite(runner, sock).start()
    isolate(tmp, sock.getsockname()[1], ddp_port)

    wav = os.path.join(tmp, "tone.f32")            # 3 秒 220 Hz 正弦（比 --seconds 长，不会先播完）
    t = np.arange(3 * b.SR_IN) / b.SR_IN
    (0.4 * np.sin(2 * np.pi * 220 * t)).astype("<f4").tofile(wav)

    args = b.parse_args(["--wav", wav, "--no-ble", "--seconds", "1.5"])
    try:
        code = await asyncio.wait_for(b.run(args, HookProxy(None, lambda *_: None)), 60)
    finally:
        await runner.cleanup()
        fake.udp.close()
    return code, fake


def check(code, fake, tmp):
    ev = [w for _, w in sorted(fake.events)]
    first = {w: i for i, w in reversed(list(enumerate(ev)))}
    last = {w: i for i, w in enumerate(ev)}
    gif = os.path.join(tmp, "ledfx_preview.gif")
    frames = 0
    if os.path.exists(gif):
        from PIL import Image
        with Image.open(gif) as im:
            frames = getattr(im, "n_frames", 1)
    checks = [
        ("退出码 0", code == 0, code),
        ("选音切到网页推流", f"PUT audio {WEB_IDX}" in ev and fake.active == (WEB_IDX, WEB_NAME), ev[:6]),
        ("先选音后开效果", first.get(f"PUT audio {WEB_IDX}", 1e9) < first.get("POST effect", -1), None),
        ("收到 PCM", fake.pcm_msgs > 10 and fake.pcm_bytes > 0 and fake.pcm_peak > 1000,
         (fake.pcm_msgs, fake.pcm_bytes, fake.pcm_peak)),
        ("DDP 画面进了预览", fake.ddp_sent > 0 and frames > 0, (fake.ddp_sent, frames)),
        ("关效果后回读确认", "DELETE effect" in ev
         and any(w == "GET virtual" for w in ev[last.get("DELETE effect", 1e9):]), None),
        ("先关效果再停推流", last.get("DELETE effect", 1e9) < first.get("stream stop", -1)
         and last.get("DELETE effect", 1e9) < last.get("ws closed", -1), ev[-5:]),
        ("退出后没有效果开着", fake.effect == {}, fake.effect),
        ("上次效果写在临时目录", os.path.isfile(b.LAST_EFFECT) and b.LAST_EFFECT.startswith(tmp), None),
    ]
    ok = True
    for name, good, info in checks:
        ok &= bool(good)
        print(f"  {'✓' if good else '✗'} {name}" + ("" if good or info is None else f"：{info}"))
    return ok


if __name__ == "__main__":
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="divoom-smoke-") as tmp:
        code, fake = asyncio.run(main(tmp))
        print(f"====== 离线验收（{time.monotonic() - t0:.1f} 秒）======")
        passed = check(code, fake, tmp)
    print("通过" if passed else "未通过")
    sys.exit(0 if passed else 1)
