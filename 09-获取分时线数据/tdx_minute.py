#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通达信 7709 协议取分时线（纯标准库，不用 pytdx）。

分时线 = 当天 240 个点，每分钟一个价格，不是 240 根 K 线。

两个命令号，结构不一样：
  0x0537 当日分时：count(2) + reserved(2) + 每点[价格增量, 均价增量, 量]
                   价格 = 第一条价格 + 增量；有均价，没有昨收
  0x0FB4 历史分时：count(2) + 昨收(f32) + 每点[价格增量, 辅助增量, 量]
                   价格 = 累加增量；有昨收，没有均价

价格单位：协议里是分（price_raw/100 = 元），均价是万分之一元（avg_raw/10000）。
时间：序号 0 对应 09:31，前 120 个点是上午，第 121 个点跳到 13:01。
      **09:30 那一条不存在**，开盘集合竞价的量被合并进 09:31。

用法：
    python3 tdx_minute.py 600000
    python3 tdx_minute.py sz000001
    python3 tdx_minute.py 600000 --date 20261204
    python3 tdx_minute.py 600000 --csv out/600000.csv
"""
import argparse
import csv
import os
import socket
import struct
import sys
import zlib

# 行情主站，公开节点，不通就换一个
HOST, PORT = "124.71.187.122", 7709

# 命令号
CMD_HANDSHAKE = 0x000D
CMD_MINUTE_TODAY = 0x0537
CMD_MINUTE_HISTORY = 0x0FB4

MARKET = {"sz": 0, "sh": 1, "bj": 2}
MARKET_NAME = {0: "sz", 1: "sh", 2: "bj"}

# ETF/LOF 的价格精度和股票不一样：股票是 0.01 元，ETF 是 0.001 元。
# 协议里都是「分」，所以 ETF 要多除 10，否则 4.06 元的 510300 会读成 40.6。
ETF_PREFIXES = ("15", "16", "50", "51", "52", "53", "56", "58")

# 分时序号 -> 时间：0 是 09:31，120 跳到 13:01
AM_START = 9 * 60 + 31   # 571
PM_START = 13 * 60 + 1   # 781
AM_POINTS = 120          # 09:31 - 11:30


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


def minute_label(index):
    """分时序号转 HH:MM，跳过午休。"""
    total = AM_START + index if index < AM_POINTS else PM_START + (index - AM_POINTS)
    return "%02d:%02d" % (total // 60, total % 60)


def price_divisor(number):
    """股票返回 1，ETF/LOF 返回 10。价格 = raw / (100 * divisor)。"""
    return 10 if number[:2] in ETF_PREFIXES else 1


def vol_unit(number):
    """ETF 的量是份，股票是手。"""
    return "份" if number[:2] in ETF_PREFIXES else "手"


def read_varint(buf, i):
    """带符号变长整数：首字节 bit6 符号位、低 6 位数据，后续字节 7 位。"""
    value = buf[i] & 0x3F
    negative = bool(buf[i] & 0x40)
    more = bool(buf[i] & 0x80)
    i += 1
    shift = 6
    while more:
        b = buf[i]
        i += 1
        value += (b & 0x7F) << shift
        shift += 7
        more = bool(b & 0x80)
    return i, (-value if negative else value)


class TdxConn(object):
    """一条 TCP 连接，握手之后可以连续发多个请求。"""

    def __init__(self, host=HOST, port=PORT, timeout=8):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.msg_id = 1
        self._handshake()

    def _handshake(self):
        # 0x000D 是心跳/握手，data 只有一个字节 0x01
        self.request(CMD_HANDSHAKE, b"\x01")

    def request(self, cmd, data):
        body_len = len(data) + 2          # 命令号那 2 字节也算进去
        head = struct.pack("<BIBHHH", 0x0C, self.msg_id, 0x01,
                           body_len, body_len, cmd)
        self.msg_id += 1
        self.sock.sendall(head + data)
        return self._read_frame()

    def _read_frame(self):
        head = b""
        while len(head) < 16:
            chunk = self.sock.recv(16 - len(head))
            if not chunk:
                raise RuntimeError("连接在响应头中断开")
            head += chunk
        if head[:4] != b"\xb1\xcb\x74\x00":
            raise RuntimeError("响应前缀不对: %r" % head[:4])
        ctrl = head[4]
        zipped_len = struct.unpack("<H", head[12:14])[0]
        raw_len = struct.unpack("<H", head[14:16])[0]
        body = b""
        while len(body) < zipped_len:
            chunk = self.sock.recv(zipped_len - len(body))
            if not chunk:
                raise RuntimeError("连接在响应体中断开")
            body += chunk
        if zipped_len != raw_len:
            body = zlib.decompress(body)
        if not (ctrl & 0x10):             # bit4 为 1 才算成功
            raise RuntimeError("服务端返回失败，ctrl=0x%02x" % ctrl)
        return body

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def fetch_today(conn, code):
    """当日分时 0x0537。返回 dict，points 里带 price / avg / volume。"""
    market, number = parse_code(code)
    # 尾部 00 00 00 93 是固定值，换成全 0 服务端也认，但按实测保持原样
    data = struct.pack("<H", market) + number.encode() + b"\x00\x00\x00\x93"
    body = conn.request(CMD_MINUTE_TODAY, data)

    count = struct.unpack("<H", body[:2])[0]
    offset = 4                          # 2 字节 count + 2 字节保留
    first_price = first_avg = 0
    divisor = price_divisor(number)
    points = []

    for index in range(count):
        offset, d_price = read_varint(body, offset)
        offset, d_avg = read_varint(body, offset)
        offset, volume = read_varint(body, offset)

        if index == 0:
            # 第一条的增量就是绝对价格，同时作为后面所有点的基准
            first_price, first_avg = d_price, d_avg
            price_raw, avg_raw = d_price, d_avg
        else:
            # 价格是「相对第一条的偏移」，不是逐条累加
            price_raw = first_price + d_price
            avg_raw = first_avg + d_avg

        points.append({
            "index": index,
            "time": minute_label(index),
            "price": price_raw / (100.0 * divisor),
            "avg": avg_raw / (10000.0 * divisor),
            "volume": volume,
        })

    if offset != len(body):
        raise RuntimeError("解析后还剩 %d 字节，结构对不上" % (len(body) - offset))

    return {
        "code": number,
        "market": MARKET_NAME[market],
        "date": None,
        "prev_close": None,
        "points": points,
        "total_volume": sum(p["volume"] for p in points),
        "vol_unit": vol_unit(number),
    }


def fetch_history(conn, code, date):
    """历史分时 0x0FB4。date 是 int，如 20261204。返回 dict，带 prev_close，无均价。"""
    market, number = parse_code(code)
    data = struct.pack("<I", date) + bytes([market]) + number.encode()
    body = conn.request(CMD_MINUTE_HISTORY, data)

    if len(body) < 6:
        raise RuntimeError("%s 没有数据（非交易日？）" % date)

    count = struct.unpack("<H", body[:2])[0]
    prev_close = struct.unpack("<f", body[2:6])[0]
    offset = 6
    price_acc = 0
    divisor = price_divisor(number)
    points = []

    for index in range(count):
        offset, d_price = read_varint(body, offset)
        offset, _aux = read_varint(body, offset)   # 辅助值，历史分时里用不到
        offset, volume = read_varint(body, offset)

        price_acc += d_price                        # 历史分时是真差分，要累加
        points.append({
            "index": index,
            "time": minute_label(index),
            "price": price_acc / (100.0 * divisor),
            "avg": None,
            "volume": volume,
        })

    if offset != len(body):
        raise RuntimeError("解析后还剩 %d 字节，结构对不上" % (len(body) - offset))

    return {
        "code": number,
        "market": MARKET_NAME[market],
        "date": date,
        "prev_close": prev_close,
        "points": points,
        "total_volume": sum(p["volume"] for p in points),
        "vol_unit": vol_unit(number),
    }


def save_csv(series, path):
    """存 csv，列：time,price,avg,volume,pct。没有昨收时 pct 为空。"""
    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    prev = series["prev_close"]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["time", "price", "avg", "volume", "pct"])
        for p in series["points"]:
            pct = ""
            if prev:
                pct = "%.2f" % ((p["price"] - prev) / prev * 100)
            writer.writerow([p["time"], "%.3f" % p["price"],
                             "" if p["avg"] is None else "%.3f" % p["avg"],
                             p["volume"], pct])
    return path


def summarize(series):
    """打印一段摘要，顺便当自检。"""
    points = series["points"]
    label = "%s%s" % (series["market"], series["code"])
    unit = series.get("vol_unit", "手")
    print("代码: %s   日期: %s   点数: %d" % (label, series["date"] or "当日", len(points)))
    if series["prev_close"]:
        print("昨收: %.3f" % series["prev_close"])
    print("首点: %s %.3f   末点: %s %.3f"
          % (points[0]["time"], points[0]["price"],
             points[-1]["time"], points[-1]["price"]))
    print("成交量合计: %d %s" % (series["total_volume"], unit))

    if series["prev_close"]:
        pct = (points[-1]["price"] - series["prev_close"]) / series["prev_close"] * 100
        print("末点涨跌幅: %+.2f%%" % pct)

    vols = [p["volume"] for p in points]
    top = max(points, key=lambda p: p["volume"])
    print("量最大的一分钟: %s %d %s" % (top["time"], top["volume"], unit))
    print("平均每分钟: %d %s" % (sum(vols) // len(vols), unit))

    # 09:31 那条含开盘集合竞价，量会明显偏大，单独点出来
    if points and points[0]["time"] == "09:31":
        print("注意: 09:31 这条含 09:30 开盘集合竞价的量，协议里没有独立的 09:30 点")


def main(argv=None):
    parser = argparse.ArgumentParser(description="通达信协议取分时线")
    parser.add_argument("code", help="股票代码，如 600000 / sz000001")
    parser.add_argument("--date", type=int, default=None,
                        help="历史分时日期，如 20261204；不给则取当日")
    parser.add_argument("--csv", default=None, help="另存 csv 的路径")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)

    with TdxConn(args.host, args.port) as conn:
        if args.date:
            series = fetch_history(conn, args.code, args.date)
        else:
            series = fetch_today(conn, args.code)

    summarize(series)
    if args.csv:
        path = save_csv(series, args.csv)
        print("已保存: %s" % path)
    return series


if __name__ == "__main__":
    main()
