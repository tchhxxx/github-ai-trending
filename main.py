import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

# ========== 可调参数 ==========
SEARCH_KEYWORDS = "llm,agent,rag,mcp,local-llm"  # 逗号 = OR（GitHub 搜索实测支持）
POOL_RECENT = 60          # 从"近7天有更新的高星AI仓库"里取多少个候选
POOL_NEW = 40             # 从"近7天新建的AI仓库"里取多少个候选
POOL_TODAY = 20           # 从"近1天新建的AI仓库"里取多少个候选（捕捉当日爆星新项目）
DAILY_MIN_STARS = 30      # 今日榜增量门槛（近1天涨星 >= 30）
WEEKLY_MIN_STARS = 80     # 本周榜增量门槛（近7天涨星 >= 80）
TOP_N_PER_WINDOW = 10     # 每个榜单最多推送几个项目
SUMMARY_MAX = 20          # 最多生成多少份 AI 摘要（覆盖两个榜去重后的项目）
# ==============================

UTC = timezone.utc
CN_TZ = timezone(timedelta(hours=8))
REQUIRED_ENV = ["GITHUB_TOKEN", "DINGTALK_WEBHOOK", "LLM_API_KEY"]
missing = [k for k in REQUIRED_ENV if not os.getenv(k)]
if missing:
    raise SystemExit(f"缺少环境变量: {', '.join(missing)}")

GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
DINGTALK_WEBHOOK = os.environ["DINGTALK_WEBHOOK"]
DINGTALK_SECRET = os.getenv("DINGTALK_SECRET", "").strip()  # 空或纯空格 = 不加签（用关键词校验的机器人）
LLM_API_KEY = os.environ["LLM_API_KEY"]
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat")

META_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "report_meta.json")
HEADERS_GITHUB = {
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
}
session = requests.Session()


def now_cn():
    return datetime.now(CN_TZ)


# ---------- 仓库内的标记文件，只记录"今天是否已成功推送" ----------
def get_meta():
    if not os.path.exists(META_FILE):
        return {}
    try:
        with open(META_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (ValueError, OSError):
        return {}


def save_meta(meta):
    with open(META_FILE, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
        f.write("\n")


# ---------- 候选池：GitHub 官方搜索 API ----------
def search_candidates():
    today = datetime.now(UTC).date()
    d1 = (today - timedelta(days=1)).isoformat()
    d7 = (today - timedelta(days=7)).isoformat()
    queries = [
        (f"pushed:>{d7} stars:>50 topic:{SEARCH_KEYWORDS} fork:false", POOL_RECENT),
        (f"created:>{d7} topic:{SEARCH_KEYWORDS} fork:false", POOL_NEW),
        (f"created:>{d1} topic:{SEARCH_KEYWORDS} fork:false", POOL_TODAY),
    ]
    found = {}
    for q, limit in queries:
        resp = session.get(
            "https://api.github.com/search/repositories",
            headers=HEADERS_GITHUB,
            params={"q": q, "sort": "stars", "order": "desc", "per_page": limit},
            timeout=30,
        )
        resp.raise_for_status()
        items = resp.json().get("items", [])
        print(f"搜索命中 {len(items)} 个: {q}")
        for item in items:
            found[item["full_name"]] = {
                "name": item["full_name"],
                "url": item["html_url"],
                "api_url": item["url"],
                "total_stars": item["stargazers_count"],
                "desc": item.get("description") or "",
            }
        time.sleep(0.5)
    return list(found.values())


# ---------- 官方 star 历史接口：每周一个桶，days[0]=周日 ----------
def fetch_star_history(repo_api_url):
    resp = session.get(
        f"{repo_api_url}/stargazers/history",
        headers=HEADERS_GITHUB,
        params={"per_page": 10},  # 10 周 = 70 天，足够覆盖 7 天窗口
        timeout=25,
    )
    resp.raise_for_status()
    return resp.json()


def build_daily_map(buckets):
    daily = {}
    for bucket in buckets:
        base = datetime.fromtimestamp(bucket["week"], UTC).date()
        for idx, count in enumerate(bucket.get("days", [])[:7]):
            daily[base + timedelta(days=idx)] = count
    return daily


def window_gain(daily_map, days, end_date):
    """end_date 为窗口最后一天（默认用昨天，避开今天未结束的半天数据）。"""
    start = end_date - timedelta(days=days - 1)
    return sum(daily_map.get(start + timedelta(days=i), 0) for i in range(days))


# ---------- AI 摘要与钉钉推送 ----------
def llm_summary(repo):
    prompt = f"""
你是开源项目分析师，根据下面仓库信息输出简短分析：
仓库名：{repo['name']}
简介：{repo['desc']}
当前总星数：{repo['total_stars']}
今日新增：{repo['g1']}⭐，近7天新增：{repo['g7']}⭐

输出格式严格：
【一句话简介】xxx
【适用场景】xxx
【风险/坑点】xxx
不要多余内容，精简，适合钉钉阅读。
如果是复刻、demo玩具、无实质内容，直接标记【低质量，跳过】
"""
    try:
        resp = session.post(
            f"{LLM_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"},
            json={"model": LLM_MODEL, "messages": [{"role": "user", "content": prompt}], "temperature": 0.3},
            timeout=60,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]
    except Exception as exc:
        return f"【一句话简介】摘要生成失败：{type(exc).__name__}\n【适用场景】-\n【风险/坑点】-"


def dingtalk_sign(secret):
    if not secret:
        return ""
    timestamp = str(round(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    hmac_code = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    sign = base64.b64encode(hmac_code).decode("utf-8")
    return f"&timestamp={timestamp}&sign={quote(sign, safe='')}"


def send_dingtalk(md_content):
    url = DINGTALK_WEBHOOK + dingtalk_sign(DINGTALK_SECRET)
    resp = session.post(
        url,
        json={"msgtype": "markdown", "markdown": {"title": "Git Hub热门项目榜", "text": md_content}},
        timeout=20,
    )
    resp.raise_for_status()
    body = resp.json()
    if body.get("errcode") != 0:
        raise RuntimeError(f"钉钉推送失败: {body}")


MEDALS = ["🥇", "🥈", "🥉"]


def format_summary(text):
    """把 LLM 的三段式输出拆成 简介 + 引用行，排版更清爽。"""
    pairs = re.findall(r"【([^】]+)】([^\n【]*)", text or "")
    info = {k.strip(): v.strip() for k, v in pairs}
    intro = info.get("一句话简介", "").strip()
    scene = info.get("适用场景", "-").strip()
    risk = info.get("风险/坑点", "-").strip()
    if not info:
        return (text or "").strip(), ""
    quote_line = f"> 适用：{scene}　｜　风险：{risk}"
    return intro, quote_line


def render_section(title, icon, hits, key, threshold, label):
    if not hits:
        return f"## {icon} {title}　暂无达标项目\n> 门槛 ≥{threshold}⭐"
    lines = [f"## {icon} {title}　TOP {len(hits)}", f"> 门槛 ≥{threshold}⭐ ｜ 按涨星排序", ""]
    for idx, repo in enumerate(hits):
        rank = MEDALS[idx] if idx < len(MEDALS) else f"{idx + 1}."
        intro, quote_line = format_summary(repo.get("summary", ""))
        lines.append(f"**{rank} [{repo['name']}]({repo['url']})**")
        lines.append(f"📈 {label} +{repo[key]}⭐　·　总 {repo['total_stars']:,}⭐　·　[Git Hub]({repo['url']})")
        if intro:
            lines.append(intro)
        if quote_line:
            lines.append(quote_line)
        lines.append("")
    return "\n".join(lines).rstrip()


def build_message(daily, weekly, now):
    return (
        f"# Git Hub AI 热门项目榜\n"
        f"> {now.strftime('%Y-%m-%d %H:%M')} (UTC+8)　｜　数据截至昨日\n"
        f"> 数据源：Git Hub 官方 star 历史接口\n\n"
        + render_section("今日热门", "🔥", daily, "g1", DAILY_MIN_STARS, "今日")
        + "\n\n"
        + render_section("本周热门", "📈", weekly, "g7", WEEKLY_MIN_STARS, "近7天")
    )


def main():
    print("=== 开始扫描 ===")
    meta = get_meta()
    today = now_cn().strftime("%Y-%m-%d")
    if meta.get("last_report_date") == today:
        print(f"今天 {today} 已成功推送过，跳过。")
        return

    candidates = search_candidates()
    print(f"候选池共 {len(candidates)} 个仓库，开始拉取 star 历史...")
    end_date = datetime.now(UTC).date() - timedelta(days=1)

    for repo in candidates:
        try:
            daily = build_daily_map(fetch_star_history(repo["api_url"]))
            repo["g1"] = window_gain(daily, 1, end_date)
            repo["g7"] = window_gain(daily, 7, end_date)
        except Exception as exc:
            print(f"  {repo['name']} star 历史获取失败: {type(exc).__name__}，跳过")
            repo["g1"] = repo["g7"] = -1
        time.sleep(0.15)

    daily_hits = sorted((r for r in candidates if r["g1"] >= DAILY_MIN_STARS), key=lambda r: -r["g1"])[:TOP_N_PER_WINDOW]
    weekly_hits = sorted((r for r in candidates if r["g7"] >= WEEKLY_MIN_STARS), key=lambda r: -r["g7"])[:TOP_N_PER_WINDOW]
    print(f"今日达标 {len(daily_hits)} 个，本周达标 {len(weekly_hits)} 个")

    unique = {r["name"]: r for r in daily_hits + weekly_hits}
    for idx, repo in enumerate(unique.values()):
        if idx >= SUMMARY_MAX:
            break
        print(f"  生成摘要: {repo['name']}")
        repo["summary"] = llm_summary(repo)

    send_dingtalk(build_message(daily_hits, weekly_hits, now_cn()))
    save_meta({"last_report_date": today, "last_report_time": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
               "daily_hits": len(daily_hits), "weekly_hits": len(weekly_hits)})
    print(f"✅ 推送完成：今日 {len(daily_hits)} 个，本周 {len(weekly_hits)} 个")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"❌ 运行失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
