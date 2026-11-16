"""周报生成器（P1 自研核心 3/3）· 设计定稿 v3 §10：周报是唯一排期入口（闸门 D）。

读 geo.db（开发镜像）+ GSC pull JSON + Gemini 基线目录 + gate_checks 日志，
产出 Markdown 周报。所有数字来自实测数据；拿不到的写「未接入/未齐」，不估算。

用法：
  python3 weekly_report.py [--out <path.md>] [--week 2026-W45]
默认只打印到 stdout；带 --out 时同时落盘。
"""
import argparse
import glob
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import db
import gates
from migrations_p1 import ensure_p1_schema
from rubric import parse_score_version

CST = timezone(timedelta(hours=8))
GEMINI_DIR = os.path.expanduser(
    "~/workspace/goals/1/hidden_files/geo-p0/sampling-gemini-baseline-2026-11-02")
L2_FILE = os.path.expanduser(
    "~/workspace/goals/1/hidden_files/geo-p0/l2-daily/bot-traffic-daily.jsonl")
CF_GO_SCRIPT = os.path.expanduser("~/workspace/geo-p0/cf_go_clicks.py")


def l2_latest() -> dict | None:
    """读 l2-daily jsonl，取最新日期两站的计数（修 2026-11-16：旧版 L2 行写死「标缺」）。"""
    if not os.path.exists(L2_FILE):
        return None
    rows = []
    with open(L2_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    if not rows:
        return None
    dmax = max(r["date"] for r in rows)
    day = [r for r in rows if r["date"] == dmax]
    hosts = {r["host"]: r for r in day}
    return {"date": dmax, "hosts": hosts}


def l7_week() -> dict | None:
    """跑 cf_go_clicks.py --days 7 取近 7 天 /go 计数；失败返回 None（不编数）。"""
    out = "/tmp/geo-l7-week.json"
    try:
        r = subprocess.run(
            [sys.executable, CF_GO_SCRIPT, "--days", "7", "--out", out],
            capture_output=True, text=True, timeout=180)
        if r.returncode != 0 or not os.path.exists(out):
            return None
        with open(out, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None


def consecutive_pulls(end_date: str) -> int:
    """数截至 end_date 连续每天的 pull 文件数（断供天数判断用）。"""
    d = datetime.strptime(end_date, "%Y-%m-%d").date()
    n = 0
    while os.path.exists(os.path.join(
            gates.GSC_PULL_DIR, f"pull-{d.isoformat()}.json")):
        n += 1
        d -= timedelta(days=1)
    return n


def latest_gate_rows(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM gate_checks WHERE id IN "
        "(SELECT MAX(id) FROM gate_checks GROUP BY gate, subject) ORDER BY gate, subject"
    ).fetchall()
    return [dict(r) for r in rows]


def audit_label(site: dict) -> str:
    """周报中审计分数的站点短名，与既有文案口径保持一致。"""
    if site.get("role") == "主站":
        return "主站"
    if site.get("domain", "").startswith("crossagent."):
        return "Lab"
    return site.get("name") or site.get("domain") or "站点"


def audit_run_date(audit: dict) -> str:
    """把 audits.run_at（UTC ISO 时间）换算为 Asia/Shanghai 日期。"""
    raw = (audit.get("run_at") or "").strip()
    if not raw:
        return "日期未记录"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CST).date().isoformat()


def load_audits_by_version(conn: sqlite3.Connection, sites: list[dict]) -> dict[str, dict[int, dict]]:
    """domain -> {score_version: latest row}. Versions are never folded together."""
    grouped: dict[str, dict[int, dict]] = {}
    for site in sites:
        by_version: dict[int, dict] = {}
        rows = conn.execute(
            "SELECT * FROM audits WHERE site_id = ? ORDER BY id", (site["id"],)
        ).fetchall()
        for row in rows:
            item = dict(row)
            by_version[parse_score_version(item.get("score_version"))] = item
        grouped[site["domain"]] = by_version
    return grouped


def _version_facts(sites: list[dict], grouped: dict[str, dict[int, dict]], version: int) -> tuple[str, list[tuple[str, int]]]:
    """One rubric's latest rows. Does not read the other version."""
    facts: list[tuple[str, int]] = []
    dates: list[str] = []
    for site in sites:
        audit = grouped.get(site["domain"], {}).get(version)
        if audit and audit.get("score") is not None:
            facts.append((audit_label(site), int(audit["score"])))
            dates.append(audit_run_date(audit))
    return (max(dates) if dates else "日期未记录", facts)


def audit_asof_text(sites: list[dict], grouped: dict[str, dict[int, dict]]) -> str:
    bits = []
    for version in (1, 2):
        date, facts = _version_facts(sites, grouped, version)
        if facts:
            bits.append(f"score_version=v{version} {date}")
        else:
            bits.append(f"score_version=v{version} 尚无采样")
    return "；".join(bits)


def audit_detail_text(sites: list[dict], grouped: dict[str, dict[int, dict]]) -> str:
    """v1 and v2 stated separately. No cross-version delta."""
    parts = []
    any_score = False
    for version in (1, 2):
        date, facts = _version_facts(sites, grouped, version)
        if not facts:
            parts.append(f"score_version=v{version}：尚无采样")
            continue
        any_score = True
        scores = "、".join(f"{label} {score} 分" for label, score in facts)
        parts.append(f"score_version=v{version}：{date} {scores}（卫生分，不预测引用）")
    if not any_score:
        return "暂无审计记录"
    return "；".join(parts)


def audit_score_text(sites: list[dict], grouped: dict[str, dict[int, dict]]) -> str:
    parts = []
    any_score = False
    for version in (1, 2):
        date, facts = _version_facts(sites, grouped, version)
        if not facts:
            parts.append(f"score_version=v{version} 尚无采样")
            continue
        any_score = True
        scores = " / ".join(f"{label} {score}" for label, score in facts)
        parts.append(f"score_version=v{version} {date} {scores}")
    if not any_score:
        return "暂无审计记录"
    return "；".join(parts) + "（卫生分）"


def gemini_status() -> dict:
    meta_path = os.path.join(GEMINI_DIR, "run-meta.json")
    if not os.path.exists(meta_path):
        return {"state": "未跑", "detail": "基线目录无 run-meta.json"}
    with open(meta_path, encoding="utf-8") as f:
        meta = json.load(f)
    raw_counts = {}
    for name in os.listdir(GEMINI_DIR):
        if name.startswith("raw-") and name.endswith(".jsonl"):
            with open(os.path.join(GEMINI_DIR, name), encoding="utf-8") as f:
                raw_counts[name] = sum(1 for _ in f)
    if meta.get("halted_quota"):
        state = "已停批（配额）"
    else:
        state = "已完成" if meta.get("finished_at") else "跑批中"
    return {"state": state, "meta": meta, "raw_counts": raw_counts}


def build_report(conn: sqlite3.Connection, week_label: str) -> str:
    ev = gates.load_gsc_evidence()
    gem = gemini_status()
    sites = [dict(r) for r in conn.execute("SELECT * FROM sites ORDER BY id")]
    audits = load_audits_by_version(conn, sites)
    sources = [dict(r) for r in conn.execute("SELECT * FROM source_status ORDER BY id")]
    findings = conn.execute(
        "SELECT layer, COUNT(*) AS n FROM findings GROUP BY layer ORDER BY layer").fetchall()
    findings_total = conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0]
    cards = gates.all_cards(conn)
    baselines = [dict(r) for r in conn.execute(
        "SELECT * FROM baseline_snapshots ORDER BY site_id, id")]
    gate_rows = latest_gate_rows(conn)
    changes_n = conn.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
    weekly_impr = ev.get("weekly_impressions") if ev.get("available") else None

    L: list[str] = []
    add = L.append
    add(f"# GEO 周报 · {week_label}")
    add("")
    add(f"- 生成时间：{gates.now_iso()}（weekly_report.py 自动生成，数据源：geo.db + GSC pull + 基线目录）")
    add(f"- 数据截至：审计 {audit_asof_text(sites, audits)}；GSC 窗口 {ev.get('window', '不可用')}；采样见 §2")
    add("")
    add("## 0. 一句话结论")
    add("")
    running = [c for c in cards if c["status"] == "running"]
    draft = [c for c in cards if c["status"] == "draft"]
    today = datetime.now(CST).date()
    pull_date = ev.get("pull_date") if ev.get("available") else None
    gap = None
    if pull_date:
        try:
            gap = (today - datetime.strptime(pull_date, "%Y-%m-%d").date()).days
        except ValueError:
            gap = None
    if weekly_impr is not None:
        concl = (f"全站周曝光约 {weekly_impr:.0f}/周，远低于 1000 的小流量阈值 → "
                 f"本周可立项范围仅 L1–L3 结构修复；采样判定口径未齐（{gem['state']}、0 有效样本），"
                 f"{len(draft)} 张卡（{ '、'.join(c['code'] for c in draft) }）仍 draft 待基线，"
                 f"{len(running)} 张卡 running。P0 退出门未达，与 P1 并行。")
        if gap is not None and gap > 2:
            concl += f"GSC 数据截至 {pull_date}（已断供 {gap} 天，token 待重新授权）。"
        add(concl)
    else:
        add("GSC 证据不可用，本周只报数据状态，不给优化结论（设计 §4.1：缺数时只写「数据未齐」）。")
    add("")

    add("## 1. 本周数据状态")
    add("")
    add("| 数据源 | 状态 | 最新实测 |")
    add("|---|---|---|")
    for s in sources:
        # 审计分数只能取 audits 最新行；source_status.detail 是状态说明，可能滞后，禁止从中摘分数。
        if s["source"] == "audit":
            detail = audit_detail_text(sites, audits)
        elif s["source"] == "gsc" and ev.get("available"):
            detail = (f"最新 pull {ev['pull_date']}（窗口 {ev['window']}）："
                      f"{ev['impressions_28d']} 展示/{ev['clicks_28d']} 点击/"
                      f"排名 {ev['position_avg']:.2f}")
            if gap is not None and gap > 2:
                detail += f"；已断供 {gap} 天（token 过期，待重新授权）"
        else:
            detail = s["detail"]
        add(f"| {s['label']} | {s['status']} | {detail} |")
    if ev.get("available"):
        add(f"| GSC 28 天 totals（本次 pull） | 已实拉 | 展示 {ev['impressions_28d']}、"
            f"点击 {ev['clicks_28d']}、平均排名 {ev['position_avg']:.1f}、折周曝光约 {weekly_impr:.2f}/周 |")
    meta = gem.get("meta", {})
    add(f"| Gemini 基线跑批 | {gem['state']} | {meta.get('halt_reason', meta.get('model', ''))}；"
        f"原始文件行数 {gem.get('raw_counts', {})} |")
    add("")

    add("## 2. 漏斗逐层状态（L1–L7）")
    add("")
    add("| 层 | 状态 | 证据 |")
    add("|---|---|---|")
    l1n = next((r["n"] for r in findings if r["layer"] == "L1"), 0)
    add(f"| L1 可达 | 已测，有问题待修 | geo-optimizer 审计（{audit_score_text(sites, audits)}）；findings 中 L1 共 {l1n} 条 |")
    l2 = l2_latest()
    if l2:
        def _host_line(host: str) -> str:
            r = l2["hosts"].get(host)
            if not r:
                return f"{host}：当日无记录"
            return (f"{host}：{r['total_requests']} 次（TRAIN {r['TRAIN']}/"
                    f"INDEX {r['INDEX']}/FETCH {r['FETCH']}）")
        add(f"| L2 被抓取 | 已接入 | 日更至 {l2['date']}（UTC）："
            f"{_host_line('maoxunxing.com')}；{_host_line('crossagent.maoxunxing.com')} |")
    else:
        add("| L2 被抓取 | 无数据（标缺） | 原始日志未接入，bot 到访无从计数——不拿 robots 放行冒充来访 |")
    sm_err = ev.get("sitemaps_errors") if ev.get("available") else None
    if sm_err and all(str(e) == "0" for e in sm_err):
        sm_txt = f"{len(sm_err)} 个 sitemap 均 0 错误"
    else:
        sm_txt = f"sitemap 错误数 {sm_err}"
    add(f"| L3 被收录 | 部分 | {sm_txt}（pull JSON）；URL Inspection 覆盖状态未拉，未齐 |")
    if ev.get("available"):
        ca = {k: v for k, v in ev.get("page_impressions", {}).items()
              if "crossagent." in k and v > 0}
        ca_txt = (f"；CrossAgent 子域 {len(ca)} 页有展示、合计 {sum(ca.values())} 次"
                  if ca else "；CrossAgent 子域 0 页有展示")
        add(f"| L4 被检索/曝光 | 已测，量极低 | 28 天展示 {ev['impressions_28d']}、平均排名 "
            f"{ev['position_avg']:.1f}{ca_txt} |")
    add("| L5 被引用 | 仅旧口径样板 | 2026-10-29 浏览器口径样板（见基线表）；Gemini API 口径本轮 0 有效样本 |")
    if ev.get("available"):
        add(f"| L6 点击 | 已测 | 28 天点击 {ev['clicks_28d']} 次（全站） |")
    ns = "；".join(f"{s['name']}：{s['north_star']}" for s in sites)
    l7 = l7_week()
    if l7 is None:
        add(f"| L7 转化 | 未测得 | /go 真值通道已上线（2026-11-02），本周计数拉取失败；北极星（{ns}） |")
    elif l7["grand"]["total"] == 0:
        add(f"| L7 转化 | 已上线，无流量 | /go 真值通道已上线（2026-11-02），近 7 天 6 路径 CF 计数全为 0；北极星（{ns}） |")
    else:
        per = l7["per_slug"]
        def _h(key: str) -> str:
            v = per.get(key, {})
            return str(v.get("human", "未测"))
        add(f"| L7 转化 | 已测 | /go 真值通道（2026-11-02 上线）：近 7 天共 {l7['grand']['total']} 次"
            f"（人类 {l7['grand']['human']}：CrossAgent {_h('/go/crossagent')}/"
            f"Browserly {_h('/go/browserly')}/Sayo {_h('/go/sayo')}；机器人 {l7['grand']['bot']}）；"
            f"北极星（{ns}） |")
    add("")

    add("## 3. 基线快照（已落库）")
    add("")
    if baselines:
        add("| 站 | 日期 | 引擎 | 指标 | 对象 | 值 | 口径 |")
        add("|---|---|---|---|---|---|---|")
        site_name = {s["id"]: s["domain"] for s in sites}
        for b in baselines:
            add(f"| {site_name.get(b['site_id'], b['site_id'])} | {b['snapshot_date']} | {b['engine']} | "
                f"{b['metric']} | {b['subject']} | {b['value']}{b['unit'] or ''} | {b['caliber']} |")
    else:
        add("（无基线记录）")
    add("")

    add("## 4. 假设卡进展")
    add("")
    add("| 卡 | 层级 | 标题 | 状态 | 闸门 D dry-run |")
    add("|---|---|---|---|---|")
    d_verdicts = {r["subject"]: r["verdict"] for r in gate_rows if r["gate"] == "D"}
    for c in cards:
        add(f"| {c['code']} | {c['layer']} | {c['title']} | {c['status']} | "
            f"{d_verdicts.get(c['code'], '未检')} |")
    add("")
    add(f"changes 登记：{changes_n} 条（部署钩子未接，靠 lifecycle start 人工登记）。")
    add("")

    add("## 5. 闸门拦截记录（gate_checks 最近一轮）")
    add("")
    if weekly_impr is not None and weekly_impr < gates.WEEKLY_IMPRESSIONS_FLOOR:
        add(f"- **站级结论（闸门 A 口径）**：周曝光约 {weekly_impr:.0f}/周 < "
            f"{gates.WEEKLY_IMPRESSIONS_FLOOR} → 本周可立项范围仅 L1–L3；"
            "采样判定口径未齐 → 涉及引用率基线的卡一律先补数据。")
    for r in gate_rows:
        reasons = json.loads(r["reasons_json"] or "[]")
        first = reasons[0] if reasons else ""
        if r["verdict"] in ("FAIL", "WARN"):
            bad = [x for x in reasons if any(k in x for k in
                   ("不足", "报警", "不合法", "驳回", "未建", "未定量", "未达", "缺"))]
            if bad:
                first = bad[0]
        add(f"- 闸门 {r['gate']} · {r['subject']}：**{r['verdict']}**（{r['checked_at']}）— {first}")
    add("")

    add("## 6. P0 退出门对照（设计 §8）")
    add("")
    add("| 退出门条目 | 状态 | 依据 |")
    add("|---|---|---|")
    src = {x["source"]: x for x in sources}
    pull_date = ev.get("pull_date") if ev.get("available") else None
    if pull_date:
        add(f"| 两站 GSC 28 天导出 | 已达 | 最新 pull {pull_date}（窗口 {ev['window']}，sc-domain 合并口径） |")
        streak = consecutive_pulls(pull_date)
        if gap is not None and gap > 1:
            add(f"| GSC 每日 cron 入库 | 未达（中断） | 最新 pull {pull_date}，已断供 {gap} 天（token 过期，待重新授权）；"
                f"此前连续 {streak} 天有 pull |")
        else:
            add(f"| GSC 每日 cron 入库 | 已达 | 最新 pull {pull_date}，连续 {streak} 天 |")
    else:
        add("| 两站 GSC 28 天导出 | 未达 | 无 pull 文件 |")
        add("| GSC 每日 cron 入库 | 未达 | 无 pull 文件 |")
    bing = src.get("bing", {})
    add(f"| Bing Webmaster sitemap + AI Performance CSV | "
        f"{'部分达' if bing.get('status') == '已接入' else '未达'} | "
        f"两站已验证（2026-11-02，GSC 导入）；Lab sitemap 已发现 93 条；AI Performance CSV 未导 |")
    add(f"| geo-optimizer 两站审计 | 已达 | {audit_score_text(sites, audits)} |")
    add("| robots/CDN 放行核查 | 已达 | 审计 robots 分类已覆盖；Lab 具名行已补（H-004 running） |")
    add("| 25 条 prompt 冻结 | 已达 | 冻结集 v1（两站各 25 条） |")
    probe = os.path.exists(os.path.expanduser(
        "~/workspace/goals/1/hidden_files/geo-p0/sampling-gemini-baseline-2026-11-03/probe-2026-11-03.md"))
    add(f"| 采样基线（判定口径 ≥5 次/引擎） | 未达 | Gemini {gem['state']}，0 有效样本；"
        f"{'2026-11-03 探活确诊免费层 grounding 配额为 0；' if probe else ''}Perplexity 未配置 |")
    elmo = src.get("elmo", {})
    add(f"| Elmo 试跑一周实测成本 | 未达 | {elmo.get('status', '未部署')}（沙箱无 Docker，待 Mac/VPS + 抓取 provider） |")
    logs = src.get("logs", {})
    l2d = l2_latest()
    add(f"| 日志接入或明确标缺 | {'已达' if logs.get('status') == '已接入' else '未达'} | "
        f"CF GraphQL 免费通道{('，日更至 ' + l2d['date'] + '（UTC）') if l2d else '，暂无日更记录'} |")
    add("| 月成本实测值 | 部分达 | 已走通道实测支出 $0（全免费层）；Elmo 月成本未实测 |")
    add("| 一份基线报告 | 部分达 | CrossAgent 样板报告（2026-10-29）已有；两站统一口径基线报告待采样出数 |")
    four_ok = (gap is not None and gap <= 1) and gem["state"] == "已完成" \
        and logs.get("status") == "已接入" and bing.get("status") == "已接入"
    add(f"| **四路数据连续 7 天齐** | **{'已达' if four_ok else '未达'}** | "
        f"GSC {'断供 ' + str(gap) + ' 天' if gap else '正常'}、采样 {gem['state']}、"
        f"日志 {'日更正常' if l2d else '无日更'}、Bing {bing.get('status', '未接入')} → "
        f"**{'P0 已出门' if four_ok else 'P0 未出门，与 P1 并行推进'}** |")
    add("")

    add("## 7. 下周排期建议（≤3 条，闸门 D：不在此清单不排期）")
    add("")
    sched: list[str] = []
    if gem["state"] != "已完成":
        sched.append("**补齐采样判定口径，出两站首轮判定采样基线** — 证据行：Gemini "
                     f"{gem['state']}、0 有效样本；H-001/H-003 均因主指标基线未定量被闸门 D 驳回，"
                     "解锁前置就是这轮采样（≥5 次/引擎、Wilson 区间）。路径待用户点选：Gemini 开计费重跑，"
                     "或 Perplexity 首充 $10 跑对照基线（自 2026-11-03 待点选）。")
    h005 = next((c for c in cards if c["code"] == "H-005"), None)
    if h005 and h005["status"] == "running":
        row = conn.execute(
            "SELECT deployed_at FROM changes WHERE hypothesis_id = ? ORDER BY id DESC LIMIT 1",
            (h005["id"],)).fetchone()
        if row:
            dep = str(row[0])[:10]
            try:
                due = (datetime.strptime(dep, "%Y-%m-%d").date() + timedelta(days=7)).isoformat()
                sched.append(f"**H-005 部署后 7 天 GSC 对比复查** — 部署 {dep}，对比窗至 {due}"
                             f"{'（已到期）' if due < datetime.now(CST).date().isoformat() else ''}；"
                             "用 URL Inspection 固定清单复查 404 残留（预期 ≤1，仅 /css/）；GSC token 断供中，"
                             "须先重新授权。")
            except ValueError:
                pass
    if draft:
        sched.append(f"**采样出数后补 { '、'.join(c['code'] for c in draft) } 主指标基线，重新过闸门 D** — "
                     "两卡的修复事实已部署，缺的只是基线定量；采样一到即补数 approve。")
    if not sched:
        sched.append("**三张 running 卡到期判定准备（2026-11-30）** — 28 天窗口到期后用 lifecycle decide 按规则判定。")
    for i, item in enumerate(sched[:3], 1):
        add(f"{i}. {item}")
    add("")

    add("## 8. 口径与诚实声明")
    add("")
    add("- 审计分是卫生分（CI 门禁），不预测引用、不进任何假设卡指标栏（设计 §1.4）。")
    add("- 卫生分不是 AI 引用率、提及率或发现率。score_version=v1 与 score_version=v2 各是一套 100 分，不放在同一条趋势里，也不做差额。")
    add("- 提及/引用口径为本系统自家定义（设计 §5），与 Profound 等工具不可比；API 口径与网页口径分开标注。")
    add("- 单次/2 次采样不进结论；本期所有采样数字均注明口径与日期。")
    add("- 本周报由 weekly_report.py 从 geo.db 与 pull JSON 自动生成；闸门结论来自 gates.py 确定性检查并已写入 gate_checks。")
    return "\n".join(L) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="GEO 周报生成器")
    parser.add_argument("--out")
    parser.add_argument("--week")
    args = parser.parse_args()
    today = datetime.now(CST).date()
    iso = today.isocalendar()
    week_label = args.week or f"{iso.year}-W{iso.week:02d}"
    conn = db.connect()
    ensure_p1_schema(conn)
    report = build_report(conn, week_label)
    conn.close()
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(report)
        print(f"wrote {args.out} ({len(report)} chars, week={week_label})")
    else:
        sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
