import base64
import hashlib
import hmac
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

# ========== 可调参数 ==========
SEARCH_KEYWORDS = "llm,agent,rag,mcp,local-llm"  # 逗号 = OR（GitHub 搜索实测支持）
POOL_RECENT = 60          # 从"近7天有更新的高星AI仓库"里取多少个候选
POOL_NEW = 40             # 从"近30天新建的AI仓库"里取多少个候选
WEEKLY_MIN_STARS = 100    # 近7天增量门槛
MONTHLY_MIN_STARS = 300   # 近30天增量门槛
TOP_N_PER_WINDOW = 5      # 每个榜单最多推送几个项目
SUMMARY_MAX = 10          # 最多生成多少份 AI 摘要（控制 DeepSeek 成本）
# ==============================

UTC = timezone.utc
CN_TZ = timezone(timedelta(hours=8))
REQUIRED_ENV = ["GITHUB_TOKEN", "GIST_TOKEN", "GIST_ID", "DINGTALK_WEBHOOK", "LLM_API_KEY"]
missing = [k for k in REQUIRED_ENV if not os.getenv(k)]
if missing:
    raise SystemExit(f"缺少环境变量: {', '.join(missing)}")

GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
GIST_TOKEN = os.environ["GIST_TOKEN"]
GIST_ID = os.environ["GIST_ID"]
DINGTALK_WEBHOOK = os.environ["DINGTALK_WEBHOOK"]
DINGTALK_SECRET = os.getenv("DINGTALK_SECRET", "")
LLM_API_KEY = os.environ["LLM_API_KEY"]
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat")

GIST_API = f"https://api.github.com/gists/{GIST_ID}"
META_FILE = "report_meta.json"
HEADERS_GITHUB = {
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
}
HEADERS_GIST = {
    "Authorization": f"Bearer {GIST_TOKEN}",
    "Accept": "application/vnd.github+json",
}
session = requests.Session()


def now_cn():
    return datetime.now(CN_TZ)


# ---------- Gist 只当作"今天是否已推送"的标记，不再存 star 快照 ----------
def get_meta():
    resp = session.get(GIST_API, headers=HEADERS_GIST, timeout=20)
    resp.raise_for_status()
    item = resp.json().get("files", {}).get(META_FILE)
    if not item:
        return {}
    if "content" in item:
        return json.loads(item["content"])
    raw = session.get(item["raw_url"], timeout=20)
    raw.raise_for_status()
    return raw.json()


def save_meta(meta):
    payload = {"files": {META_FILE: {"content": json.dumps(meta, ensure_ascii=False, indent=2)}}}
    resp = session.patch(GIST_API, headers=HEADERS_GIST, json=payload, timeout=20)
    resp.raise_for_status()


# ---------- 候选池：GitHub 官方搜索 API ----------
def search_candidates():
    today = datetime.now(UTC).date()
    d7 = (today - timedelta(days=7)).isoformat()
    d30 = (today - timedelta(days=30)).isoformat()
    queries = [
        (f"pushed:>{d7} stars:>50 topic:{SEARCH_KEYWORDS} fork:false", POOL_RECENT),
        (f"created:>{d30} topic:{SEARCH_KEYWORDS} fork:false", POOL_NEW),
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
        params={"per_page": 30},  # 30 周 = 210 天，一次请求足够覆盖 30 天窗口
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
近7天新增：{repo['g7']}⭐，近30天新增：{repo['g30']}⭐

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
        return f"【AI摘要失败】{type(exc).__name__}: {str(exc)[:120]}"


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
        json={"msgtype": "markdown", "markdown": {"title": "GitHub热门项目榜", "text": md_content}},
        timeout=20,
    )
    resp.raise_for_status()
    body = resp.json()
    if body.get("errcode") != 0:
        raise RuntimeError(f"钉钉推送失败: {body}")


def render_section(title, hits, key, threshold):
    if not hits:
        return f"## {title}：无达标项目"
    lines = [f"## {title}（门槛 ≥{threshold}⭐）"]
    for repo in hits:
        lines.append(
            f"### {repo['name']}\n"
            f"🔗 {repo['url']}\n"
            f"⭐ 总{repo['total_stars']}｜📈 近{key[1:]}天 +{repo[key]}\n"
            f"{repo.get('summary', '')}\n"
        )
    return "\n".join(lines)


def build_message(weekly, monthly, now):
    return (
        f"# GitHub AI 热门项目榜\n"
        f"> 统计时间：{now.strftime('%Y-%m-%d %H:%M')} (UTC+8)\n"
        f"> 窗口截至昨天（今天数据未完），数据源：GitHub 官方 star 历史接口\n\n"
        + render_section("近 7 天", weekly, "g7", WEEKLY_MIN_STARS)
        + "\n"
        + render_section("近 30 天", monthly, "g30", MONTHLY_MIN_STARS)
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
            repo["g7"] = window_gain(daily, 7, end_date)
            repo["g30"] = window_gain(daily, 30, end_date)
        except Exception as exc:
            print(f"  {repo['name']} star 历史获取失败: {type(exc).__name__}，跳过")
            repo["g7"] = repo["g30"] = -1
        time.sleep(0.15)

    weekly = sorted((r for r in candidates if r["g7"] >= WEEKLY_MIN_STARS), key=lambda r: -r["g7"])[:TOP_N_PER_WINDOW]
    monthly = sorted((r for r in candidates if r["g30"] >= MONTHLY_MIN_STARS), key=lambda r: -r["g30"])[:TOP_N_PER_WINDOW]
    print(f"近7天达标 {len(weekly)} 个，近30天达标 {len(monthly)} 个")

    unique = {r["name"]: r for r in weekly + monthly}
    for idx, repo in enumerate(unique.values()):
        if idx >= SUMMARY_MAX:
            break
        print(f"  生成摘要: {repo['name']}")
        repo["summary"] = llm_summary(repo)

    send_dingtalk(build_message(weekly, monthly, now_cn()))
    save_meta({"last_report_date": today, "last_report_time": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
               "weekly_hits": len(weekly), "monthly_hits": len(monthly)})
    print(f"✅ 推送完成：近7天 {len(weekly)} 个，近30天 {len(monthly)} 个")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"❌ 运行失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
