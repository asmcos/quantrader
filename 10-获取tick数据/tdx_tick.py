#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通达信 7709 协议取分笔（成交明细），纯标准库，不用 pytdx。

分笔不是逐笔撮合，是 **3 秒一个聚合快照**：一分钟最多 20 条（60/3），
时间戳只到分钟，同一分钟里的 20 条时间字段完全一样，靠顺序区分。

两个命令号，字段数量不一样：
  0x0FC5 当日分笔：count(2) + 每笔[时间(2), 价格增量, 量, 单数, 方向, 未知]
  0x0FB5 历史分笔：count(2) + 保留(4) + 每笔[时间(2), 价格增量, 量, 方向, 未知]
                    **没有「单数」字段**，按当日结构解会对不上字节

分页：单页最多 1800 条，start=0 是**最新**那一页，往后翻是更早的段。
      所以拼起来要 `新页 + 已有`，不是 append。

价格：每笔给的是**相对上一笔的增量**，必须累加；单位是分。
时间：协议里的值是「当日第几分钟」，09:25 = 565，15:00 = 900。

用法：
    python3 tdx_tick.py 600000                    # 当日分笔
    python3 tdx_tick.py sz000001                  # 深市
    python3 tdx_tick.py 600000 --date 20261204    # 历史某天
    python3 tdx_tick.py 600000 --date 20261204 --csv out/600000_tick.csv
"""
import argparse
import csv
import os
import socket
import struct
import sys
import zlib
from collections import Counter, OrderedDict

# 行情主站，公开节点，不通就换一个
HOST, PORT = "124.71.187.122", 7709

CMD_HANDSHAKE = 0x000D
CMD_TICK_TODAY = 0x0FC5
CMD_TICK_HISTORY = 0x0FB5

MARKET = {"sz": 0, "sh": 1, "bj": 2}
MARKET_NAME = {0: "sz", 1: "sh", 2: "bj"}

# 单页上限。服务端超过这个数会静默截断，不报错。
PAGE_SIZE = 1800

# ETF/LOF 的价格精度是 0.001 元，股票是 0.01 元。
# 分笔的增量单位跟着报价精度走，所以 ETF 要多除 10，否则 4.05 元的 510300 会读成 40.5。
ETF_PREFIXES = ("15", "16", "50", "51", "52", "53", "56", "58")

# 方向字段。0/1/2 是通达信按成交价和买卖盘算出来的，不是交易所原始标记。
DIRECTION = {0: "买", 1: "卖", 2: "中性", 5: "盘后", 8: "竞价"}


def is_etf(number):
    return number[:2] in ETF_PREFIXES


def price_divisor(number):
    """累加后的 raw 是「厘」（0.001 元）；ETF 的增量精度再细一位，要多除 10。"""
    return 10000.0 if is_etf(number) else 1000.0


def parse_code(code):
    """sz000001 / 000001 / sh600000 -> (market_id, 六位代码)"""
    code = str(code).strip().lower()
    if code[:2] in MARKET:
        return MARKET[code[:2]], code[2:]
    if code.startswith("6"):
        return MARKET["sh"], code
    if code.startswith(("4", "8")):
        return MARKET["bj"], code
    return MARKET["sz"], code


def minute_label(minute):
    """当日第几分钟 -> HH:MM"""
    return "%02d:%02d" % (minute // 60, minute % 60)


def read_varint(buf, pos):
    """带符号变长整数：首字节 bit7 续位、bit6 符号、低 6 位数据；后续每字节 7 位。"""
    value = buf[pos] & 0x3F
    negative = bool(buf[pos] & 0x40)
    more = bool(buf[pos] & 0x80)
    pos += 1
    shift = 6
    while more:
        byte = buf[pos]
        pos += 1
        value += (byte & 0x7F) << shift
        shift += 7
        more = bool(byte & 0x80)
    return pos, (-value if negative else value)


class TdxConn:
    """7709 长连接。一条连接可以连续发多个请求，msg_id 自增。"""

    def __init__(self, host=HOST, port=PORT, timeout=10):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.msg_id = 0
        ctrl, _ = self.request(CMD_HANDSHAKE, b"\x01")
        if not (ctrl & 0x10):
            raise RuntimeError("握手失败，ctrl=0x%02x" % ctrl)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def request(self, type_code, data):
        """返回 (ctrl, body)。ctrl 的 bit4 为 1 表示成功，0x0C 表示服务端拒绝。"""
        self.msg_id += 1
        length = len(data) + 2          # 命令号那 2 字节也算进去
        head = struct.pack("<BIBHHH", 0x0C, self.msg_id, 1,
                           length, length, type_code)
        self.sock.sendall(head + data)
        return self._read_frame()

    def _read_frame(self):
        head = b""
        while len(head) < 16:
            chunk = self.sock.recv(16 - len(head))
            if not chunk:
                raise RuntimeError("连接被关闭（读响应头）")
            head += chunk
        if head[:4] != b"\xb1\xcb\x74\x00":
            raise RuntimeError("响应前缀不对: %r" % head[:4])

        ctrl = head[4]
        zip_len = struct.unpack("<H", head[12:14])[0]
        length = struct.unpack("<H", head[14:16])[0]

        body = b""
        while len(body) < zip_len:
            chunk = self.sock.recv(zip_len - len(body))
            if not chunk:
                raise RuntimeError("连接被关闭（读响应体）")
            body += chunk

        # ZipLength != Length 就是 zlib 压缩过，相等则是明文
        if zip_len != length:
            body = zlib.decompress(body)
        return ctrl, body


def parse_ticks(body, count, has_orders, divisor=1000.0):
    """解析响应体。has_orders=True 是当日分笔（6 字段），False 是历史（5 字段）。"""
    pos = 2 if has_orders else 6      # 当日头 2 字节，历史头 6 字节
    price_raw = 0
    rows = []
    for _ in range(count):
        if pos + 2 > len(body):
            break
        minute = struct.unpack("<H", body[pos:pos + 2])[0]
        pos += 2
        pos, delta = read_varint(body, pos)
        price_raw += delta * 10       # 单位从「分」换到「厘」
        pos, volume = read_varint(body, pos)
        orders = None
        if has_orders:
            pos, orders = read_varint(body, pos)
        pos, direction = read_varint(body, pos)
        pos, _unknown = read_varint(body, pos)   # 实测恒为 0
        rows.append({
            "minute": minute,
            "time": minute_label(minute),
            "price": price_raw / divisor,
            "volume": volume,
            "orders": orders,
            "direction": direction,
        })
    if pos != len(body):
        raise RuntimeError("解析后还剩 %d 字节，结构对不上" % (len(body) - pos))
    return rows


def _fetch_pages(conn, cmd, prefix, has_orders, divisor,
                 page=PAGE_SIZE, max_pages=20):
    """倒序翻页。start=0 是最新一页，所以新页要拼在前面。"""
    rows_all, start = [], 0
    for _ in range(max_pages):
        ctrl, body = conn.request(cmd, prefix + struct.pack("<HH", start, page))
        if not (ctrl & 0x10):         # 服务端拒绝，通常是非交易日 / 无数据
            break
        if len(body) < 2:
            break
        count = struct.unpack("<H", body[:2])[0]
        rows = parse_ticks(body, count, has_orders, divisor)
        if not rows:
            break
        rows_all = rows + rows_all
        if len(rows) < page:          # 不满一页说明到底了
            break
        start += len(rows)
    return rows_all


def fetch_today(conn, code, page=PAGE_SIZE, max_pages=20):
    """当日分笔 0x0FC5。盘中调用拿到的是「到目前为止」的部分。"""
    market, number = parse_code(code)
    prefix = bytes([market, 0x00]) + number.encode()
    rows = _fetch_pages(conn, CMD_TICK_TODAY, prefix, True,
                        price_divisor(number), page, max_pages)
    return {
        "code": number,
        "market": MARKET_NAME[market],
        "date": None,
        "source": "0x0FC5 当日",
        "is_etf": is_etf(number),
        "rows": rows,
    }


def fetch_history(conn, code, date, page=PAGE_SIZE, max_pages=20):
    """历史分笔 0x0FB5。date 是 YYYYMMDD 整数，非交易日返回空。"""
    market, number = parse_code(code)
    prefix = struct.pack("<I", date) + bytes([market, 0x00]) + number.encode()
    rows = _fetch_pages(conn, CMD_TICK_HISTORY, prefix, False,
                        price_divisor(number), page, max_pages)
    return {
        "code": number,
        "market": MARKET_NAME[market],
        "date": date,
        "source": "0x0FB5 历史",
        "is_etf": is_etf(number),
        "rows": rows,
    }


def summarize(series):
    """打印统计。分笔最有用的几个角度：粒度、方向、大单落在哪。"""
    rows = series["rows"]
    label = "%s%s" % (series["market"], series["code"])
    print("代码: %s   日期: %s   接口: %s"
          % (label, series["date"] or "当日", series["source"]))
    if not rows:
        print("没有数据（非交易日，或者这只票当天没成交）")
        return

    by_minute = OrderedDict()
    for r in rows:
        by_minute.setdefault(r["time"], []).append(r)

    per_minute = Counter(len(v) for v in by_minute.values())
    print("条数: %d   覆盖: %s -> %s   分钟数: %d"
          % (len(rows), rows[0]["time"], rows[-1]["time"], len(by_minute)))
    print("每分钟条数: %s"
          % "  ".join("%d 条 × %d 分钟" % (k, v)
                      for k, v in sorted(per_minute.items(), reverse=True)[:5]))

    dirs = Counter(r["direction"] for r in rows)
    print("方向: %s"
          % "  ".join("%s %d" % (DIRECTION.get(k, str(k)), v)
                      for k, v in dirs.most_common()))

    total = sum(r["volume"] for r in rows)
    unit = "份" if series.get("is_etf") else "手"
    print("成交量: %d %s" % (total, unit))
    print("价格: %.3f - %.3f"
          % (min(r["price"] for r in rows), max(r["price"] for r in rows)))

    big = max(rows, key=lambda r: r["volume"])
    print("最大单笔: %s %.3f  %d %s"
          % (big["time"], big["price"], big["volume"], unit))

    busiest = max(by_minute.items(), key=lambda kv: sum(r["volume"] for r in kv[1]))
    print("最活跃的一分钟: %s  %d %s  %d 条"
          % (busiest[0], sum(r["volume"] for r in busiest[1]), unit, len(busiest[1])))


def write_csv(series, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["time", "price", "volume", "orders", "direction"])
        for r in series["rows"]:
            writer.writerow([r["time"], "%.3f" % r["price"], r["volume"],
                             "" if r["orders"] is None else r["orders"],
                             r["direction"]])
    print("已写入 %s（%d 行）" % (path, len(series["rows"])))


def main():
    parser = argparse.ArgumentParser(description="通达信分笔数据")
    parser.add_argument("code", help="600000 / sz000001 / sh600000")
    parser.add_argument("--date", type=int, help="YYYYMMDD，不给就是当日")
    parser.add_argument("--csv", help="导出 csv 的路径")
    parser.add_argument("--host", default=HOST, help="行情主站 IP")
    parser.add_argument("--limit", type=int, default=20, help="最多翻几页")
    args = parser.parse_args()

    with TdxConn(host=args.host) as conn:
        if args.date:
            series = fetch_history(conn, args.code, args.date, max_pages=args.limit)
        else:
            series = fetch_today(conn, args.code, max_pages=args.limit)

    summarize(series)
    if args.csv and series["rows"]:
        write_csv(series, args.csv)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, struct.error) as exc:
        sys.exit("出错了: %s" % exc)
