#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
画分笔图：每个成交快照一个点，点大小按成交量，颜色按方向。

横轴用「第几条记录」等距排，不用时间等距 —— 午休那段没有数据，
按真实分钟画会把 11:30–13:01 拉成空白，把价格压到一边。

用法：
    python3 plot_tick.py 600000
    python3 plot_tick.py 600000 --date 20261204 --save out/600000_tick.png
"""
import argparse
import os
import sys
from collections import OrderedDict

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tdx_tick import TdxConn, fetch_today, fetch_history  # noqa: E402

BUY = "#c0392b"       # A 股习惯：买盘红
SELL = "#27ae60"      # 卖盘绿
NEUTRAL = "#9aa0a6"
AFTER = "#7f8c8d"     # 盘后固定价格
AUCTION = "#e6a23c"   # 集合竞价
PRICE = "#1f3b73"
GRID = "#dddddd"

DIR_COLOR = {0: BUY, 1: SELL, 2: NEUTRAL, 5: AFTER, 8: AUCTION}
DIR_NAME = {0: "买", 1: "卖", 2: "中性", 5: "盘后", 8: "竞价"}


def draw(series, path, title=None):
    rows = series["rows"]
    if not rows:
        raise SystemExit("没有数据可画")

    n = len(rows)
    xs = list(range(n))
    prices = [r["price"] for r in rows]
    vols = [r["volume"] for r in rows]
    colors = [DIR_COLOR.get(r["direction"], NEUTRAL) for r in rows]

    max_vol = max(vols) or 1
    sizes = [8 + 55 * (v / max_vol) ** 0.35 for v in vols]

    plt.rcParams["font.sans-serif"] = ["Noto Sans CJK SC", "AR PL UKai CN", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(11, 7), sharex=True,
        gridspec_kw={"height_ratios": [3, 1], "hspace": 0.06},
    )

    # ---- 上：价格散点。同一分钟里的 20 条会挤成一小段竖线，
    #      那一小段就是这 3 秒里的价格跳动 ----
    ax1.plot(xs, prices, color=PRICE, linewidth=0.5, alpha=0.35, zorder=1)
    ax1.scatter(xs, prices, s=sizes, c=colors, alpha=0.6,
                linewidths=0, zorder=2)

    ax1.set_ylabel("价格")
    ax1.grid(True, color=GRID, linewidth=0.6, alpha=0.7)

    handles = [Line2D([0], [0], marker="o", color="w", markersize=6,
                      markerfacecolor=DIR_COLOR[k], label=DIR_NAME[k])
               for k in (0, 1, 2) if k in {r["direction"] for r in rows}]
    if handles:
        ax1.legend(handles=handles, loc="upper left", fontsize=8, frameon=False)

    # ---- 下：每分钟成交量，颜色看这一分钟主动买多还是主动卖多 ----
    by_minute = OrderedDict()
    for r in rows:
        by_minute.setdefault(r["time"], []).append(r)

    pos, heights, widths, bar_colors = [], [], [], []
    cursor = 0
    for group in by_minute.values():
        buy = sum(r["volume"] for r in group if r["direction"] == 0)
        sell = sum(r["volume"] for r in group if r["direction"] == 1)
        pos.append(cursor + len(group) / 2.0)
        heights.append(sum(r["volume"] for r in group))
        widths.append(max(1.0, len(group) * 0.86))
        bar_colors.append(BUY if buy >= sell else SELL)
        cursor += len(group)

    ax2.bar(pos, heights, width=widths, color=bar_colors, alpha=0.85)
    unit = "份" if series.get("is_etf") else "手"
    ax2.set_ylabel("成交量(%s)" % unit)
    ax2.grid(True, color=GRID, linewidth=0.6, alpha=0.7)

    # ---- 横轴刻度：首条 + 整点，间隔不小于总长的 4% ----
    ticks, labels = [0], [rows[0]["time"]]
    seen = {rows[0]["time"]}
    for i, r in enumerate(rows):
        t = r["time"]
        if t in seen or not t.endswith(":00"):
            continue
        if t[:2] not in ("09", "10", "11", "13", "14", "15"):
            continue
        seen.add(t)
        if i - ticks[-1] >= n * 0.04:
            ticks.append(i)
            labels.append(t)
    ax2.set_xticks(ticks)
    ax2.set_xticklabels(labels, fontsize=8)
    ax2.set_xlim(-2, n + 2)

    total = sum(vols)
    head = title or "%s%s %s" % (series["market"], series["code"],
                                 series["date"] or "当日")
    fig.suptitle("%s  分笔 %d 条 / %d 分钟  %d %s\n价格 %.3f - %.3f"
                 % (head, n, len(by_minute), total, unit,
                    min(prices), max(prices)), fontsize=10)

    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description="画分笔图")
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
        os.path.dirname(os.path.abspath(__file__)), "out",
        "%s_tick_%s.png" % (series["code"], tag))
    draw(series, path)
    print("已保存: %s" % path)


if __name__ == "__main__":
    main()
