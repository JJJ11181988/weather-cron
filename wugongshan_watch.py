#!/usr/bin/env python3
# wugongshan_watch.py —— 武功山反穿徒步 · 天气与灾害预警监控
#
# 【为什么温度/风不用和风天气】
#   实测：和风在山区完全不做海拔修正。金顶(1918m) 报出 25°C，比山脚芦溪县城(142m) 的 24°C 还高 1°C，
#   明显是把低海拔站点数据套到了山顶，用于登山决策会严重误导（可低估 10°C 以上）。
#   Open-Meteo 使用数字高程模型修正，同点位识别出模式海拔 1707m，温度比山脚低约 10°C，
#   符合每升高 1000m 降温约 6.5°C 的规律 —— 故山区温度/风/降水一律采用 Open-Meteo。
#
# 【灾害预警仍用和风 + nmc】
#   预警按行政区域发布，不受海拔坐标失真影响，双源交叉更可靠。
#
# 用法：
#   python wugongshan_watch.py
#   WEATHER_DRY_RUN=1 python wugongshan_watch.py
import argparse, gzip, hashlib, json, os, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import weather_hub
from notify_weather import push_all, _log

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".wgs_state.json")

# 反穿路线关键点位（坐标经腾讯地图 POI 核实，2026-12-06）
# 经典反穿：龙山村(600m) → 发云界(1600m，宿) → 金顶(1918m) → 沈子村(600m) 下山
# (名称, 纬度, 经度, 海拔m, 是否为山脊/高海拔)
POINTS = [
    ("金顶",      27.4520, 114.1786, 1918, True),   # 芦溪县与安福县交界，路线最高点
    ("发云界",    27.5218, 114.1985, 1600, True),   # 第一晚常见营地
    ("龙山村起点", 27.5345, 114.1765,  600, False),  # 万龙山乡，反穿登山口
    ("沈子村终点", 27.4510, 114.1215,  600, False),  # 下山口
]

# 武功山主要属江西萍乡芦溪县；另跨宜春袁州、吉安安福
ADCODES = ["360323", "360902", "360829"]

BJ = timezone(timedelta(hours=8))
WMO_SNOW = {71, 73, 75, 77, 85, 86}
WMO_RAIN = {61, 63, 65, 80, 81, 82}
WMO_DRIZZLE = {51, 53, 55, 56, 57}
WMO_FOG = {45, 48}
WMO_THUNDER = {95, 96, 99}


def wmo_text(code):
    if code in WMO_THUNDER: return "雷暴"
    if code in WMO_SNOW:    return "降雪"
    if code in WMO_RAIN:    return "降雨"
    if code in WMO_DRIZZLE: return "小雨"
    if code in WMO_FOG:     return "雾"
    if code in (0, 1):      return "晴"
    if code == 2:           return "多云"
    if code == 3:           return "阴"
    return f"代码{code}"


def precip_kind(code, tmin, tmax):
    """按气温修正降水相态。

    Open-Meteo 的 weather_code 在 0°C 附近常仍标为「雨」，但实际落地是雪或冻雨。
    登山决策里这个差别关乎结冰风险，必须按温度重新判定。
    """
    if tmax is not None and tmax <= 1:
        return "雪"
    if tmin is not None and tmin <= 1:
        return "雨夹雪/冻雨"
    return wmo_text(code)


def open_meteo(lat, lon, days=7):
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
           "&current=temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,"
           "weather_code,wind_speed_10m,wind_gusts_10m,visibility,cloud_cover"
           "&hourly=temperature_2m,precipitation,precipitation_probability,weather_code,"
           "wind_speed_10m,wind_gusts_10m,visibility,freezing_level_height"
           "&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_hours,"
           "wind_speed_10m_max,wind_gusts_10m_max,weather_code,sunrise,sunset"
           f"&timezone=Asia%2FShanghai&forecast_days={days}")
    # 实测存在偶发读超时（同一 URL 前两次失败、第三次成功），故重试 2 次。
    # 山区监控漏报一次可能就让行程踩进坏天气，宁可多重试。
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
            with urllib.request.urlopen(req, timeout=35) as r:
                raw = r.read()
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))
        except Exception as e:
            last = e
            if attempt < 2:
                time.sleep(3)
    raise last


def wind_level(kmh):
    if kmh is None: return 0
    for lim, lv in [(1,0),(5,1),(11,2),(19,3),(28,4),(38,5),(49,6),(61,7),(74,8),(88,9),(102,10),(117,11)]:
        if kmh < lim:
            return lv
    return 12


def day_risks(name, is_ridge, tmin, tmax, precip, phours, gust, code):
    """单日风险判定，返回 [(severity, text)]，severity: high / warn / ok"""
    out = []
    place = "山脊" if is_ridge else "山脚"

    # 大风
    gl = wind_level(gust)
    if gust >= 62:
        out.append(("high", f"阵风{gust:.0f}km/h（{gl}级）"))
    elif gust >= 39:
        out.append(("warn", f"阵风{gust:.0f}km/h（{gl}级）"))

    # 降水 × 低温 = 结冰（反穿最致命组合）
    if precip >= 0.5 and tmin <= 2:
        out.append(("high", f"{precip_kind(code, tmin, tmax)}{precip:.1f}mm/{phours:.0f}h，{tmin:.0f}°C 栈道石阶结冰"))
    elif precip >= 10:
        out.append(("high", f"降水{precip:.1f}mm，大雨山路湿滑"))
    elif precip >= 3:
        out.append(("warn", f"降水{precip:.1f}mm，路面湿滑"))

    # 温度
    if tmin <= -5:
        out.append(("high", f"最低{tmin:.0f}°C，极寒防失温"))
    elif tmin <= 0:
        out.append(("warn", f"最低{tmin:.0f}°C，夜间结冰"))

    # 雷暴
    if code in WMO_THUNDER:
        out.append(("high", f"{place}雷暴，立即下撤"))

    return out


def _h(s):
    """风险键哈希化（状态文件会提交回仓库，不存原文以免泄露位置/预警编号）"""
    return hashlib.sha1(str(s).encode("utf-8")).hexdigest()[:16]


def _trip_dates():
    """解析行程日期 WGS_TRIP，支持 "2026-12-20,2026-12-21" 或 "2026-12-20..2026-12-21"。

    返回 (start_date, end_date) 或 None。
    放 Secret 而不是 Variable：public 仓库的 Variables 是公开可见的，
    行程日期公开等于对外宣布"这几天家里没人"，属隐私信息。
    """
    raw = (os.environ.get("WGS_TRIP") or "").strip()
    if not raw:
        return None
    try:
        if ".." in raw:
            a, b = raw.split("..", 1)
        else:
            parts = [x.strip() for x in raw.split(",") if x.strip()]
            a, b = parts[0], parts[-1]
        d1 = datetime.strptime(a.strip(), "%Y-%m-%d").date()
        d2 = datetime.strptime(b.strip(), "%Y-%m-%d").date()
        return (min(d1, d2), max(d1, d2))
    except Exception:
        _log("WGS_TRIP 格式无法解析，应为 2026-12-20,2026-12-21")
        return None


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"keys": []}


def save_state(keys):
    with open(STATE_FILE, "w") as f:
        json.dump({"keys": sorted(keys), "updated": datetime.now(BJ).strftime("%Y-%m-%d %H:%M")},
                  f, ensure_ascii=False)


def collect_official_alerts():
    """官方预警双源：nmc（三个 adcode 全扫）+ 和风"""
    out = []
    try:
        for ad in ADCODES:
            for x in weather_hub.nmc_alerts(ad, None, top=10):
                if "解除" not in x["title"]:
                    out.append((_h("nmc" + x["alertid"]), f"官方预警：{x['title']}"))
    except Exception as e:
        _log("nmc 读取失败:", e)
    try:
        aw = weather_hub.qw_alert(POINTS[0][1], POINTS[0][2])
        for x in (aw.get("alerts") or aw.get("warning") or []):
            h = x.get("headline", "")
            if h and "解除" not in h:
                out.append((_h("qw" + h), f"和风预警：{h}（{x.get('severity')}）"))
    except Exception as e:
        _log("和风预警读取失败:", e)
    return out


def intrip_hourly(hours=12):
    """行程中专用：逐小时检查未来 N 小时金顶的致命条件。

    逐日数据在行程中粒度太粗 —— 山里真正要命的是"未来 3 小时会不会突然起大风/雷暴/结冰"，
    所以行程内额外做小时级扫描。
    """
    try:
        dj = open_meteo(POINTS[0][1], POINTS[0][2], 2)
    except Exception as e:
        _log("小时级数据获取失败:", e)
        return []
    h = dj["hourly"]
    now = datetime.now(BJ).replace(tzinfo=None)
    out = []
    for i, ts in enumerate(h["time"]):
        try:
            t = datetime.fromisoformat(ts)
        except ValueError:
            continue
        if t < now or t > now + timedelta(hours=hours):
            continue
        g = h["wind_gusts_10m"][i] or 0
        pr = h["precipitation"][i] or 0
        tp = h["temperature_2m"][i]
        code = h["weather_code"][i]
        msgs = []
        if g >= 62:
            msgs.append(f"阵风{g:.0f}km/h（{wind_level(g)}级）")
        if code in WMO_THUNDER:
            msgs.append("雷暴")
        if pr >= 0.3 and tp is not None and tp <= 2:
            msgs.append(f"{precip_kind(code, tp, tp)}{pr:.1f}mm/{tp:.0f}°C 结冰")
        if tp is not None and tp <= -5:
            msgs.append(f"{tp:.0f}°C 极寒")
        if msgs:
            out.append((_h(f"h{t:%m%d%H}|{'|'.join(msgs)}"),
                        f"{t:%m-%d %H}:00 金顶 " + "、".join(msgs)))
    return out


def scan_only(days=2):
    """突发风险扫描：只在「临行前 5 天 ~ 行程结束」这段时间真正干活，有新增才推送。

    为什么要有行程门控：
      行程在 12 月～1 月，若从 12 月初就每 30 分钟扫未来 2 天并推送，
      未来两个月会天天报一堆与行程无关的天气，纯属噪音。
      所以默认静默，日期一到自动开启，行程结束自动停止。
    """
    now_bj = datetime.now(BJ)
    today = now_bj.date()
    trip = _trip_dates()

    if trip is None:
        _log("武功山突发扫描：未配置行程日期 WGS_TRIP，跳过")
        print("WGS_SCAN: skip (trip not configured)")
        return 0
    if today < trip[0] - timedelta(days=5):
        _log(f"武功山突发扫描：距行程 {trip[0]} 还有 {(trip[0]-today).days} 天，未进 5 天窗口，跳过")
        print("WGS_SCAN: skip (outside window)")
        return 0
    if today > trip[1]:
        _log("武功山突发扫描：行程已结束，跳过")
        print("WGS_SCAN: skip (trip finished)")
        return 0

    found = list(collect_official_alerts())

    # 行程进行中：额外做小时级致命条件检查
    in_trip = trip[0] <= today <= trip[1]
    if in_trip:
        found.extend(intrip_hourly(12))

    # 预报类高危项：只针对行程覆盖的日子，不做无关日期播报
    try:
        dj = open_meteo(POINTS[0][1], POINTS[0][2], 7)
    except Exception as e:
        print("扫描失败：天气数据获取异常", e)
        return 1
    daily = dj["daily"]
    for i, day in enumerate(daily["time"]):
        try:
            d = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError:
            continue
        if d < trip[0] or d > trip[1]:
            continue
        rs = day_risks("金顶", True,
                       daily["temperature_2m_min"][i], daily["temperature_2m_max"][i],
                       daily["precipitation_sum"][i], daily["precipitation_hours"][i],
                       daily["wind_gusts_10m_max"][i], daily["weather_code"][i])
        for sev, txt in rs:
            if sev == "high":
                found.append((_h(f"{day}|{txt}"), f"{day[5:]} 金顶 {txt}"))

    old = set(load_state().get("keys", []))
    new = [t for k, t in found if k not in old]
    save_state({k for k, _ in found})

    if not new:
        _log(f"武功山突发扫描：当前 {len(found)} 项风险，无新增，不推送")
        print(f"WGS_SCAN: active, {len(found)} risks, 0 new (no push)")
        return 0

    content = "\n".join(f"- {t}" for t in new)
    _log(content)
    tag = "行程中突发风险" if in_trip else "临行风险提示"
    resp = push_all(f"## 武功山{tag} {now_bj:%m-%d %H:%M}\n{content}")
    if resp is None:
        print("推送失败：检查 WECOM_WEBHOOK_URL")
        print("WGS_SCAN: PUSH FAILED")
    else:
        print(f"WGS_SCAN: active, {len(found)} risks, {len(new)} new (pushed)")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="武功山反穿天气预警监控")
    p.add_argument("--days", type=int, default=7, help="预报天数（最长16）")
    p.add_argument("--alert-only", action="store_true",
                   help="仅扫描突发风险（官方预警 + 未来数日高危项），有新增才推送")
    a = p.parse_args(argv)

    if a.alert_only:
        return scan_only(days=min(a.days, 3))

    now_bj = datetime.now(BJ)
    data = {}
    for name, lat, lon, elev, is_ridge in POINTS:
        try:
            data[name] = (open_meteo(lat, lon, a.days), is_ridge)
        except Exception as e:
            _log(f"{name} 数据获取失败: {e}")

    if "金顶" not in data:
        content = f"**{now_bj:%m-%d %H:%M}** 武功山天气数据获取失败，请稍后重试"
        push_all(f"## 武功山反穿 · 监控异常\n{content}")
        return 1

    sections = []

    # 实况（金顶）
    dj = data["金顶"][0]
    cur = dj["current"]
    sections.append(
        f"**【金顶实况】**（模式海拔 {dj['elevation']:.0f}m）\n"
        f"气温 {cur['temperature_2m']:.1f}°C（体感 {cur['apparent_temperature']:.1f}°C）{wmo_text(cur['weather_code'])}\n"
        f"风 {cur['wind_speed_10m']:.0f}km/h 阵风 {cur['wind_gusts_10m']:.0f}km/h（{wind_level(cur['wind_gusts_10m'])}级）"
        f" 能见度 {(cur.get('visibility') or 0)/1000:.1f}km 湿度 {cur['relative_humidity_2m']:.0f}%")

    # 逐日风险（以金顶为准，其余点位仅在更差时提示）
    daily = dj["daily"]
    rows, worst = [], {}
    for i, day in enumerate(daily["time"]):
        if i >= a.days:
            break
        tmin, tmax = daily["temperature_2m_min"][i], daily["temperature_2m_max"][i]
        precip, ph = daily["precipitation_sum"][i], daily["precipitation_hours"][i]
        gust, code = daily["wind_gusts_10m_max"][i], daily["weather_code"][i]
        rs = day_risks("金顶", True, tmin, tmax, precip, ph, gust, code)

        # 其他点位：找出比金顶更严重的独立风险
        extra = []
        for nm, (d2, ridge2) in data.items():
            if nm == "金顶":
                continue
            dly = d2["daily"]
            r2 = day_risks(nm, ridge2, dly["temperature_2m_min"][i], dly["temperature_2m_max"][i],
                           dly["precipitation_sum"][i], dly["precipitation_hours"][i],
                           dly["wind_gusts_10m_max"][i], dly["weather_code"][i])
            for sev, txt in r2:
                if sev == "high" and not any(sev == s for s, _ in rs):
                    extra.append(f"{nm}{txt}")

        lvl = "高危" if any(s == "high" for s, _ in rs) else ("注意" if rs else "良好")
        worst[day] = (lvl, rs)
        desc = "；".join(t for _, t in rs) if rs else "无显著风险"
        if extra:
            desc += "；" + "；".join(extra[:1])
        rows.append(f"{day[5:]} [{lvl}] {precip_kind(code, tmin, tmax)} "
                    f"{tmin:.0f}~{tmax:.0f}°C 降水{precip:.1f}mm 阵风{gust:.0f}km/h\n    {desc}")

    sections.append("**【逐日风险 · 金顶】**\n" + "\n".join(rows))

    # 行程状态：让"扫描是否已启用"每天可见，避免以为在监控其实没开
    trip = _trip_dates()
    today = now_bj.date()
    if trip is None:
        sections.append(
            "**【行程状态】**\n⚠️ 未配置行程日期（仓库 Secret `WGS_TRIP`）。\n"
            "30 分钟级突发扫描当前未启用，请先设置，例：`2026-12-20,2026-12-21`")
    elif today < trip[0]:
        sections.append(
            f"**【行程状态】**\n行程 {trip[0]:%m-%d}~{trip[1]:%m-%d}，还有 {(trip[0]-today).days} 天\n"
            f"30 分钟级突发扫描将于 {(trip[0]-timedelta(days=5)):%m-%d} 自动开启")
    elif today <= trip[1]:
        sections.append(
            f"**【行程状态】**\n🔴 行程进行中（{trip[0]:%m-%d}~{trip[1]:%m-%d}）\n"
            "30 分钟级突发扫描已开启（含未来 12 小时小时级致命条件检查）")
    else:
        sections.append("**【行程状态】**\n行程已结束。如需继续监控，请更新 Secret `WGS_TRIP`")

    # 官方预警（双源）
    alerts = [t for _, t in collect_official_alerts()]
    sections.append("**【官方预警】**\n" + ("\n".join(f"- {t}" for t in alerts) if alerts else "- 当前无生效预警"))

    # 最佳窗口：优先「良好」天，其次「注意」天
    ok_days = [d for d, (lv, _) in worst.items() if lv == "良好"]
    mid_days = [d for d, (lv, _) in worst.items() if lv == "注意"]
    if ok_days:
        win = "**【建议窗口】**\n" + "、".join(d[5:] for d in ok_days[:3]) + " 条件相对最好"
    elif mid_days:
        win = ("**【建议窗口】**\n未来 " + str(a.days) + " 天无完全理想窗口；相对较好："
               + "、".join(d[5:] for d in mid_days[:3]) + "（仍需防风雨）")
    else:
        win = "**【建议窗口】**\n未来 " + str(a.days) + " 天每天都有高风险项，不建议安排反穿"
    if trip is not None and today < trip[0] - timedelta(days=7):
        win += f"\n（行程 {trip[0]:%m-%d} 距今 {(trip[0]-today).days} 天，超出预报有效期，以上窗口仅反映近期天气，不代表行程期）"
    sections.append(win)

    content = "\n\n".join(sections)
    _log(content)
    resp = push_all(f"## 武功山反穿 · 天气监控 {now_bj:%m-%d %H:%M}\n{content}")
    if resp is None:
        print("推送失败：检查 WECOM_WEBHOOK_URL")
        print("WGS_DAILY: PUSH FAILED")
    else:
        print("WGS_DAILY: sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
