"""离线对比：音频 --latency balanced / low，以及推屏循环 旧（20 ms 轮询、每圈都压色）/ 新（等新帧、同帧只压一次）。
固定随机种子 + 虚拟时钟，不连 LedFx / 蓝牙 / 音频，结果可复现（只有"压色耗时"一项随机器不同）。
运行：.venv-ledfx/bin/python -IB bridge_bench.py [--seconds 120] [--seed 1]
"""
import argparse
import os
import random
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_core import (BLOCK, LATENCY, SR_IN, SR_OUT, DropQueue, Resampler,  # noqa: E402
                         reduce_colors)


def stalls(seconds, seed):
    """事件循环被占住的时段（模拟同步 REST、压色、GC 等）：平均每 300 ms 一次，5~150 ms。"""
    rnd, t, out = random.Random(seed), 0.0, []
    while t < seconds:
        t += rnd.expovariate(1 / 0.3)
        d = rnd.uniform(0.005, 0.15)
        out.append((t, t + d))
        t += d
    return out


def audio_sim(profile, seconds, seed):
    """音频块从"最后一个采样被抓到"到"发进 websocket"的延迟。"""
    read_n, qmax = LATENCY[profile]
    step = SR_IN / SR_OUT
    rs, q = Resampler(), DropQueue(qmax)
    busy = stalls(seconds, seed)
    bi, made, lat = 0, 0, []
    chunk = np.zeros(read_n, np.float32)
    for k in range(int(seconds * SR_IN / read_n)):
        t = (k + 1) * read_n / SR_IN              # 这块读满的时刻
        for _ in rs.feed(chunk):
            last_in = ((made + 1) * BLOCK - 1) * step + 1   # 这块用到的最后一个输入采样
            q.put((made, (last_in + 1) / SR_IN))
            made += 1
        while bi < len(busy) and busy[bi][1] <= t:
            bi += 1
        if bi < len(busy) and busy[bi][0] <= t:   # 循环正忙：等忙完再一口气发
            continue
        while len(q):
            _, cap = q.pop()
            lat.append(t - cap)
    lat = np.array(lat) * 1000
    return {"块": made, "丢弃%": 100 * q.dropped / max(1, made), "平均ms": lat.mean(),
            "p50ms": np.percentile(lat, 50), "p95ms": np.percentile(lat, 95), "最大ms": lat.max()}


def display_sim(mode, scene, seconds, seed, ddp_fps=30):
    """推屏循环：返回 每秒压色次数、帧从到达到开始推的平均/最大延迟。BLE 每帧 70~90 ms。"""
    rnd = random.Random(seed)
    content = (lambda i: i % 64) if scene == "律动" else (lambda i: 0)
    t, last, cached, seen, runs, ages = 0.0, None, None, -1, 0, []
    while t < seconds:
        f = int(t * ddp_fps)
        if mode == "旧":
            runs += 1                             # 每圈都对当前帧压色
            if content(f) == last:
                t += 0.02
                continue
        else:
            if f == seen:                         # 等新帧事件，不轮询
                t = (f + 1.001) / ddp_fps         # 略过帧边界，免得浮点取整又落回 f
                continue
            seen = f
            if content(f) != cached:
                runs += 1
                cached = content(f)
            if content(f) == last:
                continue
        ages.append(t - f / ddp_fps)
        last = content(f)
        t += rnd.uniform(0.07, 0.09)
    ages = np.array(ages or [0]) * 1000
    return {"压色/秒": runs / seconds, "推屏/秒": len(ages) / seconds,
            "帧龄平均ms": ages.mean(), "帧龄最大ms": ages.max()}


def quantize_cost(n=30):
    rnd = random.Random(0)
    fr = [(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(256)]
    t = time.perf_counter()
    for _ in range(n):
        reduce_colors(fr, 16)
    return (time.perf_counter() - t) / n * 1000


def table(title, rows):
    print(f"\n{title}")
    keys = list(next(iter(rows.values())))
    print("  " + "".join(f"{k:>10}" for k in ["", *keys]))
    for name, r in rows.items():
        print("  " + f"{name:>10}" + "".join(f"{r[k]:>10.1f}" for k in keys))


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seconds", type=float, default=120)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    print(f"虚拟时长 {a.seconds:.0f} 秒，种子 {a.seed}（同参数结果完全一样）")
    table("音频：抓到 → 发进 LedFx（事件循环随机卡顿 5~150 ms）",
          {p: audio_sim(p, a.seconds, a.seed) for p in ("balanced", "low")})
    for scene in ("律动", "静止"):
        table(f"推屏循环（{scene}画面，LedFx 30 fps，BLE 70~90 ms/帧）",
              {m: display_sim(m, scene, a.seconds, a.seed) for m in ("旧", "新")})
    print(f"\n本机 16 色压色一次约 {quantize_cost():.2f} ms（随机器不同）")


if __name__ == "__main__":
    main()
