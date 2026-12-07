#!/usr/bin/env python3
"""工具站 v1 构建脚本（派生层）。

数据源：overseas-program-dataset 仓库 data/（只读消费，零回写）。
产物：index.html + assets/{style.css,app.js,data.js} + p/<id>.html + ics/*.ics + build-meta.json

派生层迁移（规格 §6，全部只在构建产物里生效，不改数据仓）：
- M1：6 条科研项目（2026-12-07 新增批次）在派生层改判 type=research_internship + tag research。
- M2：3 条已核 GPA 门槛在派生层补 gpa_min（Mitacs 85/100、Caltech SURF 2.5/4.0、HKU 3.6/4.0，均有官网出处，见规格 M2）。
- M3：6 条科研项目在派生层补 funding.kind（仅类别，不造金额；金额数字只出现在 work_conditions.note 原文里）。
- M4：费用档位由 timeline.fees[].amount.cny_estimate 派生；无 fees 或无 cny_estimate 者标「官网未列申请费」，页面明示覆盖率。
- M5：next_deadline 由 windows[]+schedule 派生，并与 calendar.json 的 confirmed 口径断言一致。
"""
import json, os, sys, glob, datetime, html, re

SRC = sys.argv[1] if len(sys.argv) > 1 else "/tmp/overseas-dataset/data"
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.dirname(os.path.abspath(__file__))
TODAY = datetime.date(2026, 12, 7)  # 构建日（与运行日一致，脚本运行时由 date 校验）
TODAY = datetime.date.today()
BUILD_TS = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

RESEARCH_IDS = {
    "ca-mitacs-globalink-research-internship",
    "us-caltech-surf",
    "at-ista-scientific-internship",
    "hk-hku-summer-research-programme",
    "at-vbc-summer-school",
    "fi-aalto-asci-summer-research",
}
GPA_DERIVED = {
    "ca-mitacs-globalink-research-internship": {"value": 85, "scale": "100"},
    "us-caltech-surf": {"value": 2.5, "scale": "4.0"},
    "hk-hku-summer-research-programme": {"value": 3.6, "scale": "4.0"},
}
FUNDING_KIND = {
    "ca-mitacs-globalink-research-internship": "stipend",
    "us-caltech-surf": "stipend",
    "at-ista-scientific-internship": "salary",
    "hk-hku-summer-research-programme": "scholarship",
    "at-vbc-summer-school": "salary",
    "fi-aalto-asci-summer-research": "salary",
}
TYPE_LABELS = {
    "research_internship": "科研实习",
    "paid_internship": "带薪实习",
    "cultural_exchange": "文化交流",
    "short_term_work": "短期工作/毕业工签",
    "working_holiday": "打工度假",
    "internship_visa": "实习签证",
}
PASSPORT_KEYS = ["mainland_china", "hong_kong_china", "taiwan_china"]
PASSPORT_LABELS = {"mainland_china": "大陆护照", "hong_kong_china": "香港护照", "taiwan_china": "台湾护照"}
STATUS_DEFS = {
    # 状态 -> (展示名, 用户已达学历等级, 在读状态)。paths 的 level 是「最低层级」语义：
    # 用户等级 >= 路径等级且 enrollment 为空或相等才算匹配（与仓库匹配引擎 edu 口径一致）。
    "ug_enrolled": ("在读本科", "bachelor_in_progress", "enrolled"),
    "graduated": ("已毕业", "bachelor_completed", "graduated"),
    "master_enrolled": ("在读硕士", "master", "enrolled"),
}
LEVEL_RANK = {"high_school": 1, "vocational": 2, "bachelor_in_progress": 3,
              "bachelor_completed": 4, "master": 5}

def d(s):
    return datetime.date.fromisoformat(s) if s else None

def first_sentence(text):
    if not text:
        return ""
    parts = re.split(r"(?<=。)", text)
    return parts[0].strip() if parts else text.strip()

def derive_deadline(prog, cal_entry=None):
    """M5：由 windows[] + schedule 派生 next_deadline。返回 dict。

    confirmed 且无未来窗口时，派生层回退 calendar.json 的最近一轮 close_date
    （仅作「最近一轮已过」展示，不显示倒计时、不入 .ics）。
    """
    tl = prog.get("timeline", {})
    sched = tl.get("schedule", {}) or {}
    conf = sched.get("date_confidence") or "unknown"
    windows = sorted(tl.get("windows", []) or [], key=lambda w: w.get("close_date") or "9999")
    future = [w for w in windows if d(w.get("close_date")) and d(w["close_date"]) >= TODAY]
    nxt = future[0] if future else None
    out = {"confidence": conf, "close_date": None, "open_date": None, "days": None,
           "est_month": None, "status": sched.get("status"), "type": sched.get("type"),
           "lead_time_days": sched.get("lead_time_days"), "window_year": None}
    if sched.get("type") == "rolling" or sched.get("status") == "always_open":
        out["status_label"] = "全年滚动"
        out["bucket"] = "rolling"
        return out
    if nxt:
        out["close_date"] = nxt["close_date"]
        out["open_date"] = nxt.get("open_date")
        out["window_year"] = nxt.get("year")
        cd = d(nxt["close_date"])
        if conf == "confirmed":
            out["days"] = (cd - TODAY).days
            out["bucket"] = "dated"
        else:
            out["est_month"] = cd.month
            out["est_year"] = cd.year
            out["bucket"] = "monthly"
        od = d(nxt.get("open_date"))
        if od and od <= TODAY <= cd:
            out["is_open"] = True
        return out
    out["status_label"] = "窗口未公布" if conf == "unknown" else "本轮已截止"
    out["bucket"] = "none"
    if conf == "inferred":
        # 派生层：无未来定日窗口时，按历年窗口的截止月份推预计月份（往年规律）
        past = [w for w in windows if d(w.get("close_date")) or d(w.get("open_date"))]
        if past:
            last = past[-1]
            ref = d(last.get("close_date")) or d(last.get("open_date"))
            y = TODAY.year if ref.month >= TODAY.month else TODAY.year + 1
            if datetime.date(y, ref.month, 1) <= TODAY:
                y += 1
            out["est_month"] = ref.month
            out["est_year"] = y
            out["window_year"] = y
            out["bucket"] = "monthly"
            out["status_label"] = "按往年规律预计"
            return out
    if conf == "confirmed" and cal_entry and cal_entry.get("close_date"):
        out["past_close"] = cal_entry["close_date"]
        out["status_label"] = f"最近一轮截止 {cal_entry['close_date']}（已过），下一轮未公布"
    return out

def fee_tier(prog):
    fees = prog.get("timeline", {}).get("fees") or []
    if not fees:
        return "unlisted", None
    vals = [f["amount"]["cny_estimate"] for f in fees
            if isinstance(f.get("amount"), dict) and f["amount"].get("cny_estimate") is not None]
    if not vals:
        return "unlisted", None
    total = sum(vals)
    if total == 0:
        return "free", total
    return ("le500" if total <= 500 else "gt500"), total

def lang_set(prog):
    lg = prog.get("eligibility", {}).get("language", {}) or {}
    req = lg.get("required")
    tests = [t.get("test") for t in lg.get("tests", []) or []]
    out = set()
    if req is False:
        out.add("no_requirement"); out.add("no_test_needed")
    if "IELTS" in tests:
        out.add("ielts")
    if any(t and t.startswith("TOEFL") for t in tests):
        out.add("toefl")
    if req is True and not tests:
        out.add("no_test_needed")
    return sorted(out)

def match_table(flags):
    """消费 match-flags.json 逐条标志，按规格 §4.5 派生三态（护照 × 在读状态）。"""
    if not flags:
        return {}
    pp = flags.get("passport", {}) or {}
    paths = (flags.get("education", {}) or {}).get("paths") or []
    table = {}
    for pk in PASSPORT_KEYS:
        pv = pp.get(pk)
        row = {}
        for sk, (_label, u_level, u_enroll) in STATUS_DEFS.items():
            if pv in (None, "missing", "unknown"):
                row[sk] = "unknown"
            elif pv == "not_eligible":
                row[sk] = "cannot"
            elif not paths:
                row[sk] = "unknown"
            else:
                def path_ok(pth):
                    lv = pth.get("level")
                    level_ok = lv == "any" or LEVEL_RANK.get(u_level, 0) >= LEVEL_RANK.get(lv, 99)
                    enroll_ok = pth.get("enrollment") in (None, u_enroll)
                    return level_ok and enroll_ok
                def constrained(pth):
                    return (pth.get("graduated_within_months") is not None
                            or (pth.get("min_years_experience") or 0) > 0)
                matched = [pth for pth in paths if path_ok(pth)]
                if any(not constrained(pth) for pth in matched):
                    row[sk] = "can"
                elif matched:
                    # 仅靠护照+在读状态判不了（还卡毕业时限/工作经验）-> 信息不足，不猜
                    row[sk] = "unknown"
                else:
                    row[sk] = "cannot"
        table[pk] = row
    return table

def main():
    programs = []
    for f in sorted(glob.glob(os.path.join(SRC, "programs", "*.json"))):
        programs.append(json.load(open(f, encoding="utf-8")))
    calendar = json.load(open(os.path.join(SRC, "calendar.json"), encoding="utf-8"))
    cal_by_id = {e["id"]: e for e in calendar["programs"]}
    matchflags = json.load(open(os.path.join(SRC, "match-flags.json"), encoding="utf-8"))["programs"]

    entries, details, assertions = [], {}, []
    fee_covered = 0
    for prog in programs:
        pid = prog["program"]["id"]
        p = dict(prog["program"])
        if pid in RESEARCH_IDS:  # M1
            p["program_type_orig"] = p["program_type"]
            p["program_type"] = "research_internship"
            if "research" not in p.get("tags", []):
                p["tags"] = p.get("tags", []) + ["research"]
        dl = derive_deadline(prog, cal_by_id.get(pid))
        # M5 断言：confirmed 条目派生 close_date 必须与 calendar.json 一致
        ce = cal_by_id.get(pid)
        if dl["confidence"] == "confirmed" and ce:
            derived_close = dl["close_date"] or dl.get("past_close")
            ok = ce.get("close_date") == derived_close
            assertions.append({"id": pid, "check": "confirmed close_date vs calendar.json",
                               "derived": derived_close, "calendar": ce.get("close_date"), "pass": ok})
        tier, fee_total = fee_tier(prog)
        if tier != "unlisted":
            fee_covered += 1
        wc = prog.get("work_conditions", {}) or {}
        entry = {
            "id": pid, "name": p["name"], "name_en": p.get("name_en"), "country": p["country"],
            "country_code": p["country_code"], "type": p["program_type"],
            "type_label": TYPE_LABELS.get(p["program_type"], p["program_type"]),
            "authority": p.get("authority"), "official_url": p.get("official_url"),
            "summary": p.get("summary"), "tags": p.get("tags", []),
            "funding_line": first_sentence(wc.get("note")),
            "funding_kind": FUNDING_KIND.get(pid),  # M3（派生）
            "passport_mainland": (prog.get("eligibility", {}).get("passport_types", {}) or {}).get("mainland_china"),
            "fee_tier": tier, "fee_total_cny": fee_total,
            "deadline": dl, "gpa_min": GPA_DERIVED.get(pid),  # M2（派生）
            "lang": lang_set(prog),
            "match": match_table(matchflags.get(pid)),
            "last_verified": prog.get("last_verified"),
        }
        entries.append(entry)
        details[pid] = prog

    # 排序：confirmed 按天数 → inferred 按预计月 → rolling/none 殿后；同档按最近核实日
    def sort_key(e):
        dl = e["deadline"]
        if dl["bucket"] == "dated":
            return (0, dl["days"], e["id"])
        if dl["bucket"] == "monthly":
            return (1, (dl.get("est_year") or 9999) * 100 + (dl.get("est_month") or 99), e["id"])
        if dl["bucket"] == "rolling":
            return (2, 0, e["id"])
        return (3, 0, e["id"])
    entries.sort(key=sort_key)

    os.makedirs(os.path.join(OUT, "assets"), exist_ok=True)
    os.makedirs(os.path.join(OUT, "p"), exist_ok=True)
    os.makedirs(os.path.join(OUT, "ics"), exist_ok=True)
    meta = {"built_at": BUILD_TS, "build_date": str(TODAY), "source": "overseas-program-dataset@b8fb7de",
            "programs": len(entries), "fee_coverage": fee_covered, "assertions": assertions}
    with open(os.path.join(OUT, "assets", "data.js"), "w", encoding="utf-8") as fh:
        fh.write("window.SITE_DATA=")
        json.dump({"meta": meta, "entries": entries}, fh, ensure_ascii=False)
        fh.write(";\n")
    with open(os.path.join(OUT, "build-meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)

    build_index(entries, meta)
    for e in entries:
        build_detail(e, details[e["id"]])
    ics_files = build_ics(entries, details)
    meta["ics_files"] = ics_files
    with open(os.path.join(OUT, "build-meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)
    fails = [a for a in assertions if not a["pass"]]
    print(f"programs={len(entries)} fee_coverage={fee_covered}/47 assertions={len(assertions)} fails={len(fails)}")
    for a in fails:
        print("ASSERT FAIL:", a)

def esc(x):
    return html.escape(str(x)) if x is not None else ""

def build_index(entries, meta):
    countries = sorted({(e["country_code"], e["country"]) for e in entries})
    types = sorted({(e["type"], e["type_label"]) for e in entries})
    country_opts = "\n".join(
        f'<label><input type="checkbox" class="f-country" value="{esc(cc)}"> {esc(cn)}</label>'
        for cc, cn in countries)
    type_opts = "\n".join(
        f'<label><input type="checkbox" class="f-type" value="{esc(t)}"> {esc(l)}</label>'
        for t, l in types)
    ics_links = ['<a href="ics/deadlines-confirmed.ics">deadlines-confirmed.ics（仅已确认日期，推荐）</a>',
                 '<a href="ics/deadlines-all.ics">deadlines-all.ics（全部，含预计）</a>']
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>海外项目工具站 · overseas-program-dataset</title>
<link rel="stylesheet" href="assets/style.css"></head>
<body>
<header><h1>海外项目工具站</h1>
<p class="sub">数据来自 <a href="https://github.com/eddieye1004/overseas-program-dataset">overseas-program-dataset</a>（{meta['programs']} 条，构建于 {meta['build_date']}）。日期口径：只有官网明示的日期才显示倒计时天数；按往年规律推断的只给预计月份；全年滚动项目不进日历订阅。</p>
</header>
<section id="match-panel">
<h2>我能申吗（轻量判断）</h2>
<label>护照类型 <select id="m-passport">
<option value="">未选择</option><option value="mainland_china">大陆护照</option>
<option value="hong_kong_china">香港护照</option><option value="taiwan_china">台湾护照</option></select></label>
<label>在读状态 <select id="m-status">
<option value="">未选择</option><option value="ug_enrolled">在读本科</option>
<option value="graduated">已毕业</option><option value="master_enrolled">在读硕士</option></select></label>
<span class="hint">只按护照与学历硬门判断，不打分；判不了的标「信息不足」。选择只存浏览器本地。</span>
</section>
<section id="filters">
<div class="fgroup"><h3>关键词</h3><input type="search" id="f-q" placeholder="名称 / 主办方 / 摘要"></div>
<div class="fgroup"><h3>国家</h3>{country_opts}</div>
<div class="fgroup"><h3>类型</h3>{type_opts}</div>
<div class="fgroup"><h3>费用（申请费，按人民币折算）</h3>
<label><input type="radio" name="f-fee" value="" checked> 全部</label>
<label><input type="radio" name="f-fee" value="free"> 免费申请</label>
<label><input type="radio" name="f-fee" value="le500"> 有申请费 ≤¥500</label>
<label><input type="radio" name="f-fee" value="gt500"> 有申请费 &gt;¥500</label>
<label><input type="radio" name="f-fee" value="unlisted"> 官网未列申请费</label>
<p class="hint">费用数据覆盖 {meta['fee_coverage']}/{meta['programs']}（其余条目官网未列或未折算，不默认免费）。</p></div>
<div class="fgroup"><h3>截止日</h3>
<label><input type="radio" name="f-dl" value="" checked> 全部</label>
<label><input type="radio" name="f-dl" value="open"> 已开放</label>
<label><input type="radio" name="f-dl" value="d30"> 30 天内截止</label>
<label><input type="radio" name="f-dl" value="d90"> 90 天内截止</label>
<label><input type="radio" name="f-dl" value="rolling"> 全年滚动</label>
<label><input type="radio" name="f-dl" value="monthly"> 按月份查看（预计）</label></div>
<div class="fgroup"><h3>GPA</h3>
<label><input type="radio" name="f-gpa" value="" checked> 不限</label>
<label><input type="radio" name="f-gpa" value="2.5@4.0"> 我的 GPA ≥2.5（4.0 制）</label>
<label><input type="radio" name="f-gpa" value="3.0@4.0"> 我的 GPA ≥3.0（4.0 制）</label>
<label><input type="radio" name="f-gpa" value="3.5@4.0"> 我的 GPA ≥3.5（4.0 制）</label>
<label><input type="radio" name="f-gpa" value="85@100"> 我的 GPA ≥85（百分制）</label>
<p class="hint">GPA 门槛数据覆盖 3/{meta['programs']}（已核 3 条先行）；未登记者不据此排除，跨分制不换算、不排除。</p></div>
<div class="fgroup"><h3>语言</h3>
<label><input type="checkbox" class="f-lang" value="no_requirement"> 无语言要求</label>
<label><input type="checkbox" class="f-lang" value="ielts"> IELTS</label>
<label><input type="checkbox" class="f-lang" value="toefl"> TOEFL</label>
<label><input type="checkbox" class="f-lang" value="no_test_needed"> 无需考试成绩</label></div>
</section>
<p id="count"></p>
<main id="list"></main>
<footer>
<h2>订阅截止提醒（.ics）</h2>
<ul>{''.join(f'<li>{x}</li>' for x in ics_links)}</ul>
<p class="hint">按国家分轨 .ics 见 ics/ 目录下 deadlines-&lt;国家代码&gt;.ics（仅有已确认/预计日期的国家生成）。事件自带提前 14 天与 3 天两档提醒；预计类事件标题带「预计·未官宣」前缀。请以官网公告为准。</p>
</footer>
<script src="assets/data.js"></script>
<script src="assets/app.js"></script>
</body></html>"""
    with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(doc)

def build_detail(e, prog):
    p = prog["program"]; el = prog.get("eligibility", {}) or {}
    tl = prog.get("timeline", {}) or {}; sched = tl.get("schedule", {}) or {}
    dl = e["deadline"]
    if dl["bucket"] == "dated":
        dl_html = f"距截止 {dl['days']} 天（{esc(dl['close_date'])}）"
    elif dl["bucket"] == "monthly":
        dl_html = f"预计 {dl.get('est_year')} 年 {dl.get('est_month')} 月截止（按往年规律，未官宣，不显示天数）"
    elif dl["bucket"] == "rolling":
        dl_html = "全年滚动"
    else:
        dl_html = esc(dl.get("status_label") or "窗口未公布")
    pp = el.get("passport_types", {}) or {}
    pp_rows = ""
    for k in PASSPORT_KEYS:
        v = pp.get(k)
        if v is None and k == "taiwan_china":
            v = pp.get("tw_china")  # 派生层归一：存量旧键 tw_china
        pp_rows += f"<tr><th>{PASSPORT_LABELS[k]}</th><td>{esc(v if v is not None else '未登记')}</td></tr>"
    if pp.get("note"):
        pp_rows += f"<tr><th>说明</th><td>{esc(pp['note'])}</td></tr>"
    edu = el.get("education", {}) or {}
    edu_html = f"<p>最低层级：{esc(edu.get('minimum_level'))}；在读要求：{esc(edu.get('enrollment_required'))}</p>"
    if e["gpa_min"]:
        edu_html += f"<p>GPA 门槛：≥{e['gpa_min']['value']}（{e['gpa_min']['scale']} 制，已核，派生层补录）</p>"
    if edu.get("note"):
        edu_html += f"<p>{esc(edu['note'])}</p>"
    paths = edu.get("paths") or []
    if paths:
        edu_html += "<ul>" + "".join(
            f"<li>{esc(x.get('level'))} / {esc(x.get('enrollment'))}</li>" for x in paths) + "</ul>"
    lg = el.get("language", {}) or {}
    lg_html = f"<p>是否要求：{esc(lg.get('required'))}</p>"
    for t in lg.get("tests", []) or []:
        lg_html += f"<p>{esc(t.get('test'))}：最低 {esc(t.get('min_score'))} {esc(t.get('note') or '')}</p>"
    if lg.get("note"):
        lg_html += f"<p>{esc(lg['note'])}</p>"
    age = el.get("age", {}) or {}; funds = el.get("funds", {}) or {}
    other_html = f"<p>年龄：{esc(age.get('min'))}–{esc(age.get('max'))} {esc(age.get('note') or '')}</p>"
    other_html += f"<p>资金证明：要求={esc(funds.get('required'))} {esc(funds.get('note') or '')}</p>"
    for r in el.get("other_requirements", []) or []:
        other_html += f"<p>{esc(r)}</p>"
    wc = prog.get("work_conditions", {}) or {}
    wc_html = f"<p>{esc(wc.get('note'))}</p>"
    if e["funding_kind"]:
        wc_html = f"<p>资助类别（派生层标注）：{esc(e['funding_kind'])}</p>" + wc_html
    fees = tl.get("fees") or []
    fees_html = "".join(
        f"<li>{esc(f.get('item'))}：{esc((f.get('amount') or {}).get('local_amount'))} "
        f"{esc((f.get('amount') or {}).get('currency'))}"
        + (f"（约 ¥{esc((f.get('amount') or {}).get('cny_estimate'))}）" if (f.get('amount') or {}).get('cny_estimate') is not None else "")
        + f" {esc((f.get('amount') or {}).get('note') or '')}</li>" for f in fees) or "<li>官网未列申请费</li>"
    win_rows = "".join(
        f"<tr><td>{esc(w.get('year'))}</td><td>{esc(w.get('open_date'))}</td><td>{esc(w.get('close_date'))}</td>"
        f"<td>{esc(w.get('status'))}</td><td>{esc(w.get('note'))}</td></tr>"
        for w in tl.get("windows", []) or [])
    docs_html = "".join(
        f"<li>{'必交' if d.get('required') else '可选'}：{esc(d.get('name'))} {esc(d.get('note') or '')}</li>"
        for d in prog.get("documents", []) or [])
    steps_html = "".join(
        f"<li><strong>{esc(s.get('step_no'))}. {esc(s.get('title'))}</strong>（{esc(s.get('duration') or '')}）"
        f"<br>{esc(s.get('description'))}</li>" for s in prog.get("steps", []) or [])
    risks_html = "".join(
        f"<li>[{esc(r.get('level'))}] {esc(r.get('description'))}</li>" for r in prog.get("risks", []) or [])
    src_html = "".join(
        f"<li>{esc(s.get('name'))}（{esc(s.get('publisher'))}，{esc(s.get('type'))}，核实 {esc(s.get('last_verified'))}）"
        f"<br><a href=\"{esc(s.get('url'))}\">{esc(s.get('url'))}</a><br>{esc(s.get('claim'))}</li>"
        for s in prog.get("sources", []) or [])
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(p['name'])} · 海外项目工具站</title>
<link rel="stylesheet" href="../assets/style.css"></head>
<body>
<p><a href="../index.html">← 返回列表</a></p>
<header><h1>{esc(p['name'])}</h1>
<p>{esc(p.get('name_en'))}</p>
<p>国家：{esc(p['country'])} · 类型：{esc(e['type_label'])} · 主办方：{esc(p.get('authority'))}</p>
<p>官方链接：<a href="{esc(p.get('official_url'))}">{esc(p.get('official_url'))}</a></p>
<p class="dl">窗口：{dl_html}（状态 {esc(sched.get('status'))}，日期可信度 {esc(sched.get('date_confidence'))}）</p>
<p>{esc(p.get('summary'))}</p></header>
<h2>窗口与历年</h2>
<p>{esc(sched.get('cycle_note') or '')}</p>
<table><tr><th>年份</th><th>开放</th><th>截止</th><th>状态</th><th>说明</th></tr>{win_rows}</table>
<h2>资格 · 护照</h2><table>{pp_rows}</table>
<h2>资格 · 学历</h2>{edu_html}
<h2>资格 · 语言</h2>{lg_html}
<h2>资格 · 其他</h2>{other_html}
<h2>资助与条件</h2>{wc_html}
<h2>费用</h2><ul>{fees_html}</ul>
<h2>材料</h2><ul>{docs_html}</ul>
<h2>步骤</h2><ol>{steps_html}</ol>
<h2>风险</h2><ul>{risks_html}</ul>
<h2>来源与核实</h2>
<p>最近核实：{esc(prog.get('last_verified'))}</p><ul>{src_html}</ul>
</body></html>"""
    with open(os.path.join(OUT, "p", e["id"] + ".html"), "w", encoding="utf-8") as fh:
        fh.write(doc)

def ics_escape(s):
    return str(s).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")

def build_ics(entries, details):
    def event(uid, date_str, title, desc):
        return "\r\n".join([
            "BEGIN:VEVENT",
            f"UID:{uid}", f"DTSTAMP:{BUILD_TS}",
            f"DTSTART;VALUE=DATE:{date_str}", f"DTEND;VALUE=DATE:{date_str}",
            f"SUMMARY:{ics_escape(title)}", f"DESCRIPTION:{ics_escape(desc)}",
            "BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-P14D", "DESCRIPTION:deadline-14d", "END:VALARM",
            "BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-P3D", "DESCRIPTION:deadline-3d", "END:VALARM",
            "END:VEVENT"])
    def cal(events):
        return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0",
                            "PRODID:-//overseas-program-dataset//tool-site-v1//CN",
                            *events, "END:VCALENDAR"]) + "\r\n"
    all_ev, conf_ev, by_country = [], [], {}
    for e in entries:
        prog = details[e["id"]]
        dl = e["deadline"]
        url = prog["program"].get("official_url") or ""
        lead = dl.get("lead_time_days")
        desc = f"官方链接：{url}；以官网公告为准。"
        if lead:
            desc += f"备材料提前量 lead_time_days={lead}（备材料参考，不改变提醒档位）。"
        evs = []
        if dl["bucket"] == "dated":
            for w in prog.get("timeline", {}).get("windows", []) or []:
                cd = d(w.get("close_date"))
                if cd and cd >= TODAY:
                    evs.append((event(f"{e['id']}-{w.get('year')}@overseas-dataset",
                                      cd.strftime("%Y%m%d"), f"{e['name']} 截止", desc), True))
        elif dl["bucket"] == "monthly" and dl.get("est_year") and dl.get("est_month"):
            ev_date = f"{dl['est_year']:04d}{dl['est_month']:02d}01"
            evs.append((event(f"{e['id']}-{dl.get('window_year')}@overseas-dataset",
                              ev_date, f"预计·未官宣 {e['name']} 截止（预计月份）", desc), False))
        for ev, is_conf in evs:
            all_ev.append(ev)
            if is_conf:
                conf_ev.append(ev)
            by_country.setdefault(e["country_code"], []).append(ev)
    files = {}
    with open(os.path.join(OUT, "ics", "deadlines-all.ics"), "w", encoding="utf-8", newline="") as fh:
        fh.write(cal(all_ev)); files["deadlines-all.ics"] = len(all_ev)
    with open(os.path.join(OUT, "ics", "deadlines-confirmed.ics"), "w", encoding="utf-8", newline="") as fh:
        fh.write(cal(conf_ev)); files["deadlines-confirmed.ics"] = len(conf_ev)
    for cc, evs in sorted(by_country.items()):
        fn = f"deadlines-{cc}.ics"
        with open(os.path.join(OUT, "ics", fn), "w", encoding="utf-8", newline="") as fh:
            fh.write(cal(evs)); files[fn] = len(evs)
    return files

if __name__ == "__main__":
    main()
