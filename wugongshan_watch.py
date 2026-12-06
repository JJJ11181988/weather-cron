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
import argparse, gzip, json, os, sys, urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import weather_hub
from notify_weather import push_all, _log

# 反穿路线关键点位：(名称, 纬度, 经度, 海拔m, 是否为山脊/高海拔)
POINTS = [
    ("金顶",   27.4575, 114.1797, 1918, True),
    ("发云界", 27.4800, 114.1600, 1600, True),
    ("山脚起点", 27.4700, 114.1300,  450, False),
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
    req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
    with urllib.request.urlopen(req, timeout=35) as r:
        raw = r.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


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


def main(argv=None):
    p = argparse.ArgumentParser(description="武功山反穿天气预警监控")
    p.add_argument("--days", type=int, default=7, help="预报天数（最长16）")
    a = p.parse_args(argv)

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

    # 官方预警（双源）
    alerts = []
    try:
        for ad in ADCODES:
            for x in weather_hub.nmc_alerts(ad, None, top=10):
                if "解除" not in x["title"]:
                    alerts.append(f"官方：{x['title']}")
    except Exception as e:
        _log("nmc 读取失败:", e)
    try:
        aw = weather_hub.qw_alert(POINTS[0][1], POINTS[0][2])
        for x in (aw.get("alerts") or aw.get("warning") or []):
            h = x.get("headline", "")
            if h and "解除" not in h:
                alerts.append(f"和风：{h}（{x.get('severity')}）")
    except Exception as e:
        _log("和风预警读取失败:", e)
    sections.append("**【官方预警】**\n" + ("\n".join(f"- {t}" for t in alerts) if alerts else "- 当前无生效预警"))

    # 最佳窗口：优先「良好」天，其次「注意」天
    ok_days = [d for d, (lv, _) in worst.items() if lv == "良好"]
    mid_days = [d for d, (lv, _) in worst.items() if lv == "注意"]
    if ok_days:
        sections.append("**【建议窗口】**\n" + "、".join(d[5:] for d in ok_days[:3]) + " 条件相对最好")
    elif mid_days:
        sections.append("**【建议窗口】**\n未来 " + str(a.days) + " 天无完全理想窗口；相对较好："
                        + "、".join(d[5:] for d in mid_days[:3]) + "（仍需防风雨）")
    else:
        sections.append("**【建议窗口】**\n未来 " + str(a.days) + " 天每天都有高风险项，不建议安排反穿")

    content = "\n\n".join(sections)
    _log(content)
    resp = push_all(f"## 武功山反穿 · 天气监控 {now_bj:%m-%d %H:%M}\n{content}")
    if resp is None:
        print("推送失败：检查 WECOM_WEBHOOK_URL")
    return 0


if __name__ == "__main__":
    sys.exit(main())
