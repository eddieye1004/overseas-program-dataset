#!/usr/bin/env python3
"""工具站 v1 验收抽查（规格 §7），对构建产物与原始 JSON 逐项核对。"""
import json, glob, os, re, sys, datetime

SITE = os.path.dirname(os.path.abspath(__file__))
SRC = "/tmp/overseas-dataset/data"
TODAY = datetime.date(2026, 12, 7)
raw = {}
for f in glob.glob(os.path.join(SRC, "programs", "*.json")):
    d = json.load(open(f, encoding="utf-8"))
    raw[d["program"]["id"]] = d
data_js = open(os.path.join(SITE, "assets", "data.js"), encoding="utf-8").read()
site = json.loads(data_js[len("window.SITE_DATA="):].rstrip().rstrip(";"))
E = {e["id"]: e for e in site["entries"]}
lines = []
def log(s): lines.append(s); print(s)

log("== §7.1 六维筛选抽查（每维 2 条，与原始 JSON 手工口径核对） ==")
# 国家：FI 应只含 fi-* 两条
fi = sorted(e["id"] for e in site["entries"] if e["country_code"] == "FI")
exp = sorted(pid for pid, p in raw.items() if p["program"]["country_code"] == "FI")
log(f"国家 FI: 站点 {fi} == 原始 {exp} -> {fi == exp}")
# 类型（M1 派生）：research 应为 6 条科研
res = sorted(e["id"] for e in site["entries"] if e["type"] == "research_internship")
log(f"类型 research_internship: {len(res)} 条 {res}")
# 费用：抽 au-462（cny 合计 120+4000+4700=8820 -> gt500）、at-rwr（1540+1720=3260 -> gt500）
for pid, want in [("au-462-work-holiday", "gt500"), ("at-rwr-card-vhq", "gt500")]:
    fe = raw[pid]["timeline"]["fees"]
    tot = sum(f["amount"]["cny_estimate"] for f in fe if f["amount"].get("cny_estimate") is not None)
    log(f"费用 {pid}: 原始 cny 合计 {tot} 站点档位 {E[pid]['fee_tier']}（期望 {want}）-> {E[pid]['fee_tier'] == want}")
# 截止日：at-vbc confirmed 2027-01-11 -> 距 2026-12-07 为 35 天
vbc = E["at-vbc-summer-school"]
want_days = (datetime.date(2027, 1, 11) - TODAY).days
log(f"截止 at-vbc: 站点 days={vbc['deadline']['days']} 手算 {want_days} -> {vbc['deadline']['days'] == want_days}")
ista = E["at-ista-scientific-internship"]
log(f"截止 ISTA(rolling): bucket={ista['deadline']['bucket']} -> {ista['deadline']['bucket'] == 'rolling'}")
# GPA（M2 派生）：mitacs 85/100、hku 3.6/4.0 在位；aalto 无 gpa_min
log(f"GPA mitacs={E['ca-mitacs-globalink-research-internship']['gpa_min']} hku={E['hk-hku-summer-research-programme']['gpa_min']} aalto={E['fi-aalto-asci-summer-research']['gpa_min']}")
# 语言：aalto required=true 无 tests -> no_test_needed；ista required=false -> no_requirement
log(f"语言 aalto={E['fi-aalto-asci-summer-research']['lang']} ista={E['at-ista-scientific-internship']['lang']}")
ielts_ids = [pid for pid, p in raw.items() if any(t.get('test') == 'IELTS' for t in p['eligibility']['language'].get('tests', []) or [])]
ok = all('ielts' in E[pid]['lang'] for pid in ielts_ids)
log(f"语言 IELTS 原始 {ielts_ids} 站点均含 ielts -> {ok}")

log("== §7.2 倒计时抽查（confirmed 3 条，日期回指 windows/calendar） ==")
cal = {e["id"]: e for e in json.load(open(os.path.join(SRC, "calendar.json")))["programs"]}
for pid in ["at-vbc-summer-school", "us-caltech-surf", "ie-working-holiday-authorisation"]:
    e = E[pid]
    log(f"{pid}: 站点 close={e['deadline']['close_date']} calendar close={cal[pid].get('close_date')} days={e['deadline']['days']}")

log("== §7.3 .ics 抽查 ==")
all_ics = open(os.path.join(SITE, "ics", "deadlines-all.ics"), encoding="utf-8").read()
conf_ics = open(os.path.join(SITE, "ics", "deadlines-confirmed.ics"), encoding="utf-8").read()
log(f"all 事件 {all_ics.count('BEGIN:VEVENT')}，confirmed 事件 {conf_ics.count('BEGIN:VEVENT')}，VALARM {all_ics.count('BEGIN:VALARM')}（每事件 2 档）")
log(f"预计前缀事件: {[l for l in all_ics.splitlines() if l.startswith('SUMMARY')]}")

log("== §7.4 详情页数字回指抽查（5 条 × 抽数字核对在原始 JSON 中存在） ==")
import random
random.seed(7)
for pid in ["fi-aalto-asci-summer-research", "au-462-work-holiday", "us-j1-summer-work-travel", "de-chancenkarte", "hk-hku-summer-research-programme"]:
    page = open(os.path.join(SITE, "p", pid + ".html"), encoding="utf-8").read()
    src_dump = json.dumps(raw[pid], ensure_ascii=False)
    nums = [n for n in re.findall(r"\d[\d,\.]*", page) if len(n) >= 2]
    sample = random.sample(nums, min(3, len(nums)))
    res = {n: (n.replace(",", "") in src_dump.replace(",", "") or n in src_dump) for n in sample}
    log(f"{pid}: 抽 {sample} -> {res}（注：构建日/距截止天数等派生数字不在此列，抽中派生数字记 False 需人工辨）")

log("== §7.5 适配三态抽查（A/B/C 画像的护照+学历两维 vs match-samples verdicts） ==")
ms = json.load(open(os.path.join(SRC, "match-samples.json"), encoding="utf-8"))
prof = {"A": ("mainland_china", "ug_enrolled"), "B": ("mainland_china", "graduated"), "C": ("taiwan_china", "graduated")}
diff = 0; total = 0
for pid, verdicts in ms["verdicts"].items():
    for s, (pk, sk) in prof.items():
        v = verdicts[s]
        dims = {d["dim"]: d["kind"] for d in v["dims"]}
        if dims.get("passport") not in ("pass", "fail") or dims.get("education") not in ("pass", "fail"):
            continue
        total += 1
        expect = "can" if (dims["passport"] == "pass" and dims["education"] == "pass") else "cannot"
        got = E[pid]["match"][pk][sk]
        if expect != got:
            diff += 1
            log(f"  差异 {pid} 画像{s}: 引擎两维口径 {expect} vs 站点 {got}")
log(f"可比对 {total} 组，差异 {diff} 组")

with open(os.path.join(SITE, "验收抽查-20261207.txt"), "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
