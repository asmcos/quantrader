#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
画分时图：价格线、均价线、成交量，昨收画一条基准线。

横轴用「第几个点」等距排，不用时间等距 —— 11:30 到 13:01 中间没有数据，
按时间画会把午休那段拉成空白，价格线被压扁。行情软件都是这么处理的。

用法：
    python3 plot_minute.py 600000
    python3 plot_minute.py 600000 --date 20261204 --save out/600000_1204.png
"""
import argparse
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tdx_minute import TdxConn, fetch_today, fetch_history  # noqa: E402

UP = "#c0392b"      # A 股习惯：涨红
DOWN = "#27ae60"    # 跌绿
PRICE = "#1f3b73"
AVG = "#e6a23c"
GRID = "#dddddd"


def draw(series, path, title=None):
    points = series["points"]
    n = len(points)
    xs = range(n)
    prices = [p["price"] for p in points]
    avgs = [p["avg"] for p in points]
    vols = [p["volume"] for p in points]

    prev = series["prev_close"]
    base = prev if prev else prices[0]
    last = prices[-1]
    pct = (last - base) / base * 100 if base else 0

    plt.rcParams["font.sans-serif"] = ["Noto Sans CJK SC", "AR PL UKai CN", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(11, 7), sharex=True,
        gridspec_kw={"height_ratios": [3, 1], "hspace": 0.06},
    )

    # ---- 上：价格 + 均价 ----
    ax1.plot(xs, prices, color=PRICE, linewidth=1.2, label="价格")
    if any(a is not None for a in avgs):
        ax1.plot(xs, avgs, color=AVG, linewidth=1.0, label="均价")
    ax1.axhline(base, color="#888888", linestyle="--", linewidth=0.8)

    # 昨收上方填红、下方填绿，和行情软件一个观感
    ax1.fill_between(xs, prices, base, where=[p >= base for p in prices],
                     color=UP, alpha=0.12, interpolate=True)
    ax1.fill_between(xs, prices, base, where=[p < base for p in prices],
                     color=DOWN, alpha=0.12, interpolate=True)

    ax1.set_ylabel("价格")
    ax1.grid(True, color=GRID, linewidth=0.6, alpha=0.7)
    ax1.legend(loc="upper left", fontsize=8, frameon=False)

    # ---- 下：成交量 ----
    colors = [UP if prices[i] >= (prices[i - 1] if i else base) else DOWN
              for i in range(n)]
    ax2.bar(xs, vols, color=colors, width=0.8)
    ax2.set_ylabel("成交量(手)")
    ax2.grid(True, color=GRID, linewidth=0.6, alpha=0.7)

    # ---- 横轴刻度：第一个点 + 整点，且间隔不小于 15 个点，避免挤在一起 ----
    ticks, labels = [0], [points[0]["time"]]
    for i, p in enumerate(points):
        t = p["time"]
        if i and t.endswith(":00") and t[:2] in ("10", "11", "13", "14", "15"):
            if i - ticks[-1] >= 15:
                ticks.append(i)
                labels.append(t)
    ax2.set_xticks(ticks)
    ax2.set_xticklabels(labels, fontsize=8)
    ax2.set_xlim(-1, n)

    head = title or "%s%s %s" % (series["market"], series["code"],
                                 series["date"] or "当日")
    # 当日分时协议不给昨收，只能用首点价格当基准，标题里要写清楚
    base_label = "昨收 %.3f" % base if series["prev_close"] else "基准 %.3f(首点)" % base
    fig.suptitle("%s  分时 %d 点  量 %d 手\n%s    末价 %.3f    %+.2f%%"
                 % (head, n, series["total_volume"], base_label, last, pct), fontsize=10)

    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description="画分时图")
    parser.add_argument("code", help="股票代码，如 600000")
    parser.add_argument("--date", type=int, default=None, help="历史日期，如 20261204")
    parser.add_argument("--save", default=None, help="png 保存路径")
    parser.add_argument("--host", default=None)
    args = parser.parse_args(argv)

    host_kw = {"host": args.host} if args.host else {}
    with TdxConn(**host_kw) as conn:
        if args.date:
            series = fetch_history(conn, args.code, args.date)
        else:
            series = fetch_today(conn, args.code)

    tag = str(args.date) if args.date else "today"
    path = args.save or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "out", "%s_%s.png" % (series["code"], tag))
    draw(series, path)
    print("已保存: %s" % path)


if __name__ == "__main__":
    main()
