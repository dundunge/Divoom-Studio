"""测屏幕实时推图能跑多少帧，并排查计时是否可信。

三组测量：
  A. 直接调 bleak 写一个小包（等确认），看单次 BLE 往返多久
  B. 库的 static_image 推 30 帧（等确认模式），统计每帧耗时和总墙钟时间
  C. 打印库的诊断计数，核对写入是否真的成功
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from push import BUILTIN, N, require_address  # noqa: E402

BG = (0, 0, 0)
WR = "49535343-8841-43f4-a8d4-ecbe34729bb3"


def shifted(pixels, dy):
    rows = [pixels[i * N:(i + 1) * N] for i in range(N)]
    if dy > 0:
        rows = rows[dy:] + [[BG] * N] * dy
    return [p for r in rows for p in r]


async def main():
    import bleak
    from divoom_protocol import DivoomClient, build_packet
    pet = BUILTIN["pet"]()
    frames = [pet, shifted(pet, 2)]
    async with DivoomClient() as c:
        await c.connect(require_address())
        await c.init_session()
        ble = c._ble
        print(f"bleak 后端：{type(ble._backend).__name__}，MTU={ble.mtu_size}")

        # A. 单次写（等确认）：发亮度 100，不改变画面
        pkt = build_packet(bytes([0x74, 100]), c.session)
        ts = []
        for _ in range(5):
            t = time.perf_counter()
            await ble.write_gatt_char(WR, pkt, response=True)
            ts.append(time.perf_counter() - t)
        print("A 单包等确认耗时(ms)：", [round(x * 1000, 1) for x in ts])

        # B. 推 30 帧
        c._use_write_with_response = True
        times = []
        wall = time.perf_counter()
        for i in range(30):
            t = time.perf_counter()
            await c.static_image(frames[i % 2])
            times.append(time.perf_counter() - t)
        wall = time.perf_counter() - wall
        avg = sum(times) / len(times)
        print(f"B 30 帧总耗时 {wall:.2f}s，平均每帧 {avg*1000:.1f} ms"
              f"（约 {30/wall:.1f} fps），最快 {min(times)*1000:.1f} / 最慢 {max(times)*1000:.1f} ms")

        # C. 诊断
        d = c.diagnostics.as_dict()
        keep = {k: d[k] for k in d if any(s in k for s in ("write", "error", "state", "mtu"))}
        print("C 诊断：", keep)
        await c.static_image(pet)


if __name__ == "__main__":
    asyncio.run(main())
