# -*- coding: utf-8 -*-
"""数据预热：把核心池的 5 日分时一次性拉到本地缓存。

东方财富接口有分钟级限流，因此这里用「慢速串行 + 失败长退避」，
跑一次后回测与优化全部离线可用。

为什么要分四种结局（2026-11-02 自审）：
    warm 的唯一目的是**把缓存刷新到今天**。但 market.fetch_trends 在接口挂掉时
    不会抛错，而是**降级**返回更早写下的缓存（带 stale 标记）——原实现把这种
    返回值当成成功：实测 2026-11-02 跑 warm()，13 只标的里 11 只其实是 10-20 的
    旧文件，脚本仍打印「完成：成功 15 / 失败 0」。唯一的观测点就这样把「数据陈旧」
    抹掉了，而 backtest / weekly / exitstudy 全都吃这份缓存。
    所以结局必须是四种，不能合成「成功/失败」两桶：
      fresh   —— 真的联网拉到了，点数与日数都对；
      stale   —— 降级，用的是旧缓存（没刷到），记下 as_of；
      partial —— 拉到了，但日数不够 ndays（停牌、新股、接口截断）；
      fail    —— 抛错，重试用尽。
    另外还要核对「所有标的的最后交易日是否同一天」：backtest.trading_days() 取的是
    各标的日期的**并集**，窗口一旦错开，5 天回测会拼成跨越两三周、后段只剩一两只
    标的的假窗口（2026-11-02 实测：13 天里有 7 天只有 1~3 只标的）。

退出码（给 shell / 自动化用，别指望读屏）：
    0 = 全部 fresh 且窗口一致；1 = 有 fail；2 = 没有 fail，但有 stale / partial / 窗口错开。
    2 不并进 0：「刷到了」和「能跑但不是新的」是两件事，脚本自己得先分得清。
"""
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import market      # noqa: E402
import strategy    # noqa: E402

NDAYS = 5
ATTEMPTS = 3
WAIT_BASE = 25          # 退避 25s / 50s
SPACING = 6             # 每只之间间隔，避开东财分钟级限流
# 历史多日分时原来只有东财 push2his 一个来源：该域名 2026-12-15 盘中整段
# 「TLS 握手后被对端直接断开」（push2 主域正常、腾讯正常），warmup 15 只全部
# 降级 → 回测数据集只剩旧缓存、只剩 3 只标的有当日窗口。腾讯 day/query 一次
# 请求就能给出最近 5 个交易日的分钟线与累计量额，同口径可拼出同一个窗口，
# 作为东财多日窗口的第二来源。
TX_DAYS_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query?code=%s"
TX_DAYS_MAX = 5         # 腾讯 day/query 固定返回最近 5 个交易日
# 这些异常说明代码或数据结构坏了，不是限流。重试只会把 bug 拖成 75 秒的「限流」，
# 最后在 fail 里留一个代码，读日志的人看不出是代码问题。
NO_RETRY = (KeyError, IndexError, TypeError, AttributeError, NameError)
# 连续这么多只标的「重试到底仍是降级」就不再重试后面的：这说明整条接口挂了，
# 再逐只等 75 秒只是把盘前例行拖成一个小时，刷不回来一分数据。
GIVE_UP_STREAK = 3


def _tx_symbol(code):
    code = str(code)
    if code.startswith("11") or code[0] in "56":
        return "sh" + code
    return "sz" + code


def parse_tx_days(text, code, ndays):
    """把腾讯 day/query 的响应解析成与东财 trends2 同构的 ticks。

    行格式 `HHMM 价格 累计量 累计额`（量单位为手，额单位为元）：
    vol 取当日相邻两行的累计量差、avg 取 累计额/(累计量*100)，
    与 market.fetch_trends_tx 对当日分时的口径完全一致。
    保留最近 ndays 个交易日，升序排列；不足 ndays 天时原样返回（由
    _classify 判 partial），解析不出任何点返回 None。
    """
    text = text or ""
    if not isinstance(text, str) or not text.lstrip().startswith("{"):
        return None
    d = json.loads(text)
    sym = _tx_symbol(code)
    node = ((d or {}).get("data") or {}).get(sym) or {}
    arr = [x for x in (node.get("data") or []) if x.get("data")]
    if not arr:
        return None
    arr.sort(key=lambda x: str(x.get("date") or ""))
    arr = arr[-max(1, int(ndays)):]

    ticks = []
    for day_blob in arr:
        ds = str(day_blob.get("date") or "")
        if len(ds) != 8:
            continue
        day = "%s-%s-%s" % (ds[:4], ds[4:6], ds[6:8])
        prev = 0.0
        for line in day_blob.get("data") or []:
            p = str(line).split()
            if len(p) < 4:
                continue
            hm = p[0]
            if len(hm) < 4:
                continue
            # 腾讯多日分时每个交易日 267 行：多了 13:00 与 15:01~15:30（盘后）。
            # 东财 trends2 是 09:30~11:30 + 13:01~15:00 共 241 行，回测基线、
            # dashboard 口径都按这份分钟序列标定；不裁掉会让同一天多出 26 根
            # 均价几乎不动的盘后点，把 VWAP/动量/低点反弹悄悄改掉。
            if not ("0930" <= hm <= "1130" or "1301" <= hm <= "1500"):
                continue
            try:
                price = float(p[1])
                cvol = float(p[2])
                camt = float(p[3])
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            avg = camt / (cvol * 100) if cvol else price
            ticks.append({
                "t": "%s %s:%s" % (day, hm[:2], hm[2:]),
                "price": price,
                "vol": max(0.0, cvol - prev),
                "avg": round(avg, 4),
            })
            prev = cvol

    if not ticks:
        return None
    qt = (node.get("qt") or {}).get(sym) or []
    name = qt[1] if len(qt) > 1 else None
    try:
        preclose = float(qt[4]) if len(qt) > 4 and qt[4] else None
    except (TypeError, ValueError):
        preclose = None
    return {"code": str(code), "name": name, "preclose": preclose,
            "ticks": ticks, "source": "tx_days"}


def _fetch_tx_days(code, ndays):
    """东财多日分时不可用时的第二来源。失败一律返回 None，不抛异常。"""
    url = TX_DAYS_URL % _tx_symbol(code)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as r:
            txt = r.read().decode("utf-8", "ignore")
        return parse_tx_days(txt, code, ndays)
    except Exception:  # noqa: BLE001
        return None


def _persist_multi(code, ndays, out):
    """多日窗口按「最近 N 个交易日」落盘，文件名用抓取日、_as_of 记真实截止日。

    与 market._store_today 的多日分支保持同一格式；不调用该私有函数是为了
    让本模块能独立在云端（HEAD 版 market 尚无此函数时）运行。
    """
    days = sorted({(t.get("t") or "")[:10] for t in (out.get("ticks") or [])} - {""})
    if not days:
        return out
    path = market._cpath("trends_%s_%d_%s.json"
                         % (str(code), int(ndays), time.strftime("%Y%m%d")))
    market._write(path, {"_ts": time.time(), "_as_of": days[-1], "data": out})
    return out


def _classify(tr, ndays):
    """把一次 fetch_trends 的返回值分成 fresh / stale / partial / fail。"""
    if not tr:
        return "fail", "返回空"
    ticks = tr.get("ticks") or []
    if not ticks:
        return "fail", "0 根分时"
    days = sorted({t["t"][:10] for t in ticks})
    if tr.get("stale"):
        return "stale", tr.get("stale_reason") or "降级缓存"
    if len(days) < ndays:
        return "partial", "只有 %d 天（要 %d 天），截至 %s" % (len(days), ndays, days[-1])
    return "fresh", ""


def warm(codes=None, ndays=NDAYS, verbose=True):
    """拉取 ndays 日分时。返回汇总 dict（见模块 docstring 的四种结局）。

    codes=None 才代表「整池」；传空列表是「一只都不抓」——原实现用
    `codes or strategy.CORE_POOL` 把两者合成一回事，调用方想抓 0 只时
    会意外拉满 15 只、跑满两分钟。
    """
    if codes is None:
        codes = strategy.CORE_POOL
    codes = [str(c) for c in codes]
    buckets = {"fresh": [], "stale": [], "partial": [], "fail": []}
    why = {}            # code -> 结论文案
    last_day = {}       # code -> 最后一根分时的日期
    total = len(codes)

    stale_streak = 0    # 连续「重试到底仍是降级」的标的数，见 GIVE_UP_STREAK
    for i, c in enumerate(codes, 1):
        tr = None
        state = note = ""
        for attempt in range(ATTEMPTS):
            try:
                tr = market.fetch_trends(c, ndays=ndays, ttl=0)
            except NO_RETRY:
                raise
            except Exception as e:  # noqa: BLE001
                tr = None
                if attempt == ATTEMPTS - 1:
                    kind = type(e).__name__
                    if verbose:
                        print("[%d/%d] %s 失败：%s: %s" % (i, total, c, kind, str(e)[:80]))
                    buckets["fail"].append(c)
                    why[c] = "%s: %s" % (kind, str(e)[:60])
                else:
                    wait = WAIT_BASE * (attempt + 1)
                    if verbose:
                        print("[%d/%d] %s 重试中，等待 %ds… (%s)"
                              % (i, total, c, wait, str(e)[:60]))
                    time.sleep(wait)
                continue

            state, note = _classify(tr, ndays)
            if state == "fresh":
                break
            # 东财多日窗口不可用（stale）时，先试腾讯多日分时第二来源；
            # 拿到完整的 ndays 天窗口就落盘按新鲜处理，避免整池只剩旧缓存。
            code_s = str(c)
            if (state == "stale" and 1 < ndays <= TX_DAYS_MAX
                    and len(code_s) == 6 and code_s.isdigit()):
                fb = _fetch_tx_days(c, ndays)
                if fb:
                    fs, _fn = _classify(fb, ndays)
                    if fs == "fresh":
                        _persist_multi(c, ndays, fb)
                        tr, state = fb, fs
                        note = "东财不可用，已用腾讯多日分时兜底"
                        break
            # 降级 = 这一次没刷到，只是拿旧文件顶上。对「把缓存刷到今天」来说
            # 它就是失败，必须重试。原实现这里直接 break 去记账，重试分支只对
            # **完全没有缓存**的标的生效（那种情况 fetch_trends 才抛错），于是
            # 最常见的情形——接口抽风、旧文件还在——一次都不重试：
            # 2026-11-16 实测 12/15 只第一次降级就定了稿，而同一台机器隔几分钟
            # 再连同一个主机就能拉通；反倒是不带缓存的 511260 老老实实等了 25s/50s。
            # 代价可控：一次降级约 30s（内部已含 5 次快重试），比一整天拿旧数据算
            # 回归基线便宜得多。partial（停牌/新股/接口截断）不重试，重试也变不出
            # 那几天的行情。
            if state == "stale" and attempt < ATTEMPTS - 1 and stale_streak < GIVE_UP_STREAK:
                wait = WAIT_BASE * (attempt + 1)
                if verbose:
                    print("[%d/%d] %s 降级，重试中，等待 %ds… (%s)"
                          % (i, total, c, wait, note[:50]))
                time.sleep(wait)
                continue
            break
        if tr is None:
            continue

        state, note = _classify(tr, ndays)
        buckets[state].append(c)
        why[c] = note
        stale_streak = stale_streak + 1 if state == "stale" else 0
        ticks = tr.get("ticks") or []
        days = sorted({t["t"][:10] for t in ticks})
        last_day[c] = days[-1] if days else None
        if verbose:
            label = {"fresh": "", "stale": "  [降级]", "partial": "  [不完整]"}.get(state, "")
            print("[%d/%d] %s %s  %d 点  日数 %d%s%s"
                  % (i, total, c, (tr.get("name") or c), len(ticks), len(days), label,
                     ("  " + note) if note else ""))
        if i < total:
            time.sleep(SPACING)

    out = {
        "requested": total,
        "fresh": buckets["fresh"],
        "stale": buckets["stale"],
        "partial": buckets["partial"],
        "fail": buckets["fail"],
        "why": why,
        "last_day": last_day,
        "window_mismatch": [],
    }
    # 窗口一致性：所有标的最后一次分时必须是同一天。
    # 不一致时回测的日期并集会拼出「只有一两只标的的交易日」，指标照算、看着正常。
    got = {v for v in last_day.values() if v}
    out["window_mismatch"] = sorted(got) if len(got) > 1 else []
    if verbose:
        _report(out)
    return out


def _report(out):
    n = out["requested"]
    print("\n完成：fresh %d / 降级 %d / 不完整 %d / 失败 %d（共 %d）"
          % (len(out["fresh"]), len(out["stale"]), len(out["partial"]),
             len(out["fail"]), n))
    for key, title in (("stale", "降级（没刷到，用的是旧缓存）"),
                       ("partial", "不完整（日数不够）"),
                       ("fail", "失败")):
        if out[key]:
            print("  %s：%s" % (title, "、".join(
                "%s（%s）" % (c, out["why"].get(c, "")) for c in out[key])))
    if out["window_mismatch"]:
        print("  窗口不一致：最后交易日有 %d 种（%s）——回测按日期并集会拼出"
              "跨越数周的假窗口，先补齐数据再跑回测"
              % (len(out["window_mismatch"]), "、".join(out["window_mismatch"])))


def main(codes=None, ndays=NDAYS):
    out = warm(codes=codes, ndays=ndays)
    if out["fail"]:
        return 1
    if out["stale"] or out["partial"] or out["window_mismatch"]:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
