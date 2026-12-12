#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
overseas-program-dataset 数据校验脚本

用途：
    校验 data/programs/*.json 是否符合 data/schema.json 的结构要求，
    并可选检查所有官方链接是否存活。

设计原则：
    1. 零第三方依赖（只用标准库），确保任何环境可运行
    2. 错误信息清晰可操作（指出文件、字段、原因）
    3. 退出码可用于 CI：0 = 全部通过，1 = 存在错误

用法：
    python scripts/validate.py                  # 仅结构校验（离线）
    python scripts/validate.py --check-links    # 附加链接存活检查
    python scripts/validate.py --json           # 以 JSON 输出报告
    python scripts/validate.py --strict         # 警告也视为失败
"""

import argparse
import http.cookiejar
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, date
from urllib.parse import urlsplit

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(REPO_ROOT, "data")
PROGRAMS_DIR = os.path.join(DATA_DIR, "programs")
SCHEMA_PATH = os.path.join(DATA_DIR, "schema.json")

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ID_RE = re.compile(r"^[a-z0-9-]+$")
COUNTRY_CODE_RE = re.compile(r"^[A-Z]{2}$")
URL_RE = re.compile(r"^https?://")

# 来源新鲜度阈值（天）——超过则告警
STALE_DAYS = 180

# 时区容错（天）——CI runner 使用 UTC，维护者可能按本地时区（如 GMT+8）记录核实日期，
# 两者最多相差约 1 天。超前该阈值以内视为正常的本地/UTC 偏移，不作错误处理；
# 超前更多才判为「核实日期在未来」。
FUTURE_TOLERANCE_DAYS = 1

# note 维护词软警告（呈现修复批二 格2-8，问题⑦第 3 条「防复发」）。
# 口径刻意取窄：只查路径含 note 的字段、只认下面这组过程词。宽词（如「复核 /
# 本次 / 命中」）在正常结论句里也会出现，全抓会让警告泛滥、失去信噪比，
# 保鲜轮就不会再看这份清单了。命中只报 warning 不报 error：存量是历史维护
# 叙事，逐条改写是保鲜轮的活，校验器的职责是让它每轮可见、点名到条目。
NOTE_MAINTENANCE_WORDS = (
    "抓取", "连接重置", "无头浏览器", "源码命中", "检索命中", "考据",
    "爬取", "爬虫", "抓不到", "访问失败", "重试了", "本次核查", "我方",
)

# note 类字段长度上限（与格 2-3 的裁句验收线一致）：超长 note 往往是把
# 维护流水整段塞进了结论字段。
NOTE_LENGTH_LIMIT = 300

NOTE_PATH_RE = re.compile(r"note", re.IGNORECASE)

VALID_REGIONS = {
    "oceania", "asia", "europe", "north_america",
    "south_america", "africa", "global",
}

VALID_PROGRAM_TYPES = {
    "working_holiday", "paid_internship",
    "internship_visa", "cultural_exchange", "short_term_work",
}

VALID_MECHANISMS = {
    "ballot", "first_come_first_served",
    "rolling", "appointment", "annual_negotiation",
}

VALID_ELIGIBILITY_STATUS = {
    "eligible", "not_eligible", "conditional", "unknown",
}

VALID_EDUCATION_LEVELS = {
    "high_school", "vocational", "bachelor_in_progress",
    "bachelor_completed", "master", "doctorate", "any",
}

# 教育路径（P3）。词表必须与 match_readiness.EDU_PATH_KEYS / schema.paths 一致：
# 三处任一不同步，就会出现「schema 允许、引擎不读」或反之的静默分歧。
VALID_ENROLLMENT_STATES = {"enrolled", "graduated"}
VALID_DURATION_UNITS = {"months", "weeks", "semesters", "academic_years"}

VALID_CURRENCIES = {
    "AUD", "NZD", "JPY", "KRW", "USD", "EUR", "GBP",
    "CNY", "HKD", "TWD", "SGD", "PLN", "DKK", "SEK", "NOK",
    "CAD", "CHF", "THB", "MYR", "VND", "IDR", "ILS", "TRY",
    # 冰岛克朗：毕业后求职居留的生活费与申请费都以 ISK 计价，官方不折欧元。
    "ISK",
}

VALID_LANGUAGE_TESTS = {
    "IELTS", "TOEFL_iBT", "PTE", "Cambridge", "CEFR", "OET", "none",
}

VALID_WINDOW_STATUS = {"upcoming", "open", "closed", "unknown"}

# 配额四态。空值语义必须显式：旧口径 quota=null 同时兼指「无配额」「官方未公布」
# 「还没查」三种完全不同的情况，读的人分不出来，也排不出待办。
#   capped        有具体配额，须带 quota + quota_basis + quota_source
#   no_quota      无配额：官方明确不设上限，或该项目对中国大陆护照不分配名额
#   not_published 官方设限额但未公布数字，须带 quota_source
#   unverified    尚未核实 —— 本身是合格产出，会形成可见的待办清单
VALID_QUOTA_STATUS = {"capped", "no_quota", "not_published", "unverified"}
VALID_QUOTA_BASIS = {"annual", "concurrent"}

# 窗口日历（timeline.schedule）。这一块是「名额雷达」的数据地基，纪律只有一条：
# 区分「官方写了的日期」与「按往年规律推的日期」，且不许互相冒充。
#   fixed_dates   每年由官方逐次公布、不遵循固定月日（抽签制、放完即止）
#   annual_cycle  每年在相近月份重开，可据往年推断
#   rolling       全年滚动，无窗口概念
#   no_window     项目不开放申请或对本护照不开放
VALID_SCHEDULE_TYPE = {"fixed_dates", "annual_cycle", "rolling", "no_window"}
VALID_SCHEDULE_STATUS = {"open", "closed", "upcoming", "always_open", "unknown"}
VALID_DATE_CONFIDENCE = {"confirmed", "inferred", "unknown"}

# 深度补全字段（批三，深度标准 C1–C4 的字段位）。六个字段全部可选：缺失不报错
# （缺口由摘要卡如实标注），但只要写了就必须格式成立——半成品结构比没有更误导人。
#   next_window_certainty.state 三态与 C2 一一对应：已官宣 / 按往年规律推定 / 未公布
#   funding_amount.period 发放口径
VALID_CERTAINTY_STATES = {"confirmed", "inferred", "unpublished"}
VALID_FUNDING_PERIODS = {"one_off", "monthly", "annual"}

VALID_REQUIREMENT_TYPES = {
    "health_check", "criminal_record", "insurance", "no_dependents",
    "return_ticket", "government_support_letter", "enrollment_proof",
    "internship_contract", "blocked_account", "no_prior_visa",
    "residency_requirement",
    # —— P1b-1 拆分：原值 above 保留兼容，新增值承担被拆分出去的具体语义 ——
    # 家属类（原 no_dependents 的 5 种实际语义）
    "no_child_dependents", "no_other_dependents", "dependents_cannot_work",
    "dependents_allowed", "dependents_separate_application",
    # 签证史/参加史类（原 no_prior_visa 的 5 种实际语义）
    "program_once_in_lifetime", "program_once_per_project",
    "prior_same_category_visa", "program_participation_cap",
    "prior_specific_visa_required",
    # 学籍/学历证明类（原 enrollment_proof 的 3 种实际语义）
    "degree_completed_proof", "enrollment_or_degree_proof",
    "credential_scoring_input",
    # 其他：声明文件（原挂在 no_dependents 下的婚姻状况声明）
    "declaration_document",
    # —— P1c：把「在地」从 residency_requirement 里拆出来 ——
    # 原值同时装着「持何身份」与「递交时人不在地理哪一侧」两种语义，引擎只能
    # 靠一条兜底正则把后者当身份判，判出来的类别是错的（方向也错：把「你必须
    # 人在英国才能递交」说成「你差一段留学经历」）。拆开后 identity→residency、
    # location→本值，`precondition_kind()` 对两者显式双映射。
    "location_requirement",
}

VALID_RISK_LEVELS = {"info", "warning", "critical"}

VALID_TAGS = {
    "no_quota_cap", "ballot_required", "first_come_first_served", "rolling",
    "once_in_lifetime", "renewable", "requires_agency", "no_agency_needed",
    "farm_work_available", "high_wage", "low_cost", "requires_degree",
    "stem_friendly", "high_demand",
    "cultural_exchange", "engineering_friendly", "paid", "unpaid",
    "english_required", "no_english_required", "residency_required",
}

# ---------------------------------------------------------------------------
# 来源可信度分级
#
# 本项目的核心承诺是「每条数据可追溯到官方来源」。如果 sources 里混入百科、
# 自媒体、商业博客，这个承诺就自我瓦解了。因此在 CI 层面强制拦截。
#
#   A = 官方一手来源（政府/使领馆/移民局/官方法规库）
#   B = 项目本体国际组织官网（IAESTE / AIESEC 等）
#   C = 高校官方部门、国际组织、其他可核验机构
#   D = 百科/自媒体/商业博客/来源不明 —— 禁止作为 source 出现
# ---------------------------------------------------------------------------

# D 级：出现即报错，必须删除或替换为官方来源
FORBIDDEN_SOURCE_DOMAINS = {
    "baike.baidu.com", "baike.so.com", "zh.wikipedia.org", "en.wikipedia.org",
    "wikipedia.org", "zhihu.com", "xiaohongshu.com", "douban.com",
    "sohu.com", "sina.com.cn", "sina.com", "163.com", "qq.com",
    "toutiao.com", "csdn.net", "jianshu.com", "medium.com", "quora.com",
    "expatmoney.com", "nomadlist.com", "internations.org",
}

# A 级：政府/使领馆/移民局官方域名片段
OFFICIAL_GOV_FRAGMENTS = (
    ".gov", ".govt", ".gob.", ".gouv.", ".gov.uk", ".go.jp", ".go.kr",
    "europa.eu", "un.org", "oecd.org", "imo.org",
    "canada.ca", "gov.uk", "irishimmigration.ie", "ireland.ie",
    "homeaffairs.gov.au", "immigration.govt.nz",
    "make-it-in-germany.com", "verwaltung.bund.de", "diplo.de",
    "gesetze-im-internet.de",
    "j1visa.state.gov", "state.gov",
    # 日本台湾交流协会（koryu.or.jp）：日台之间唯一的签证受理窗口，性质等同驻外
    # 使领馆——双方无正式邦交，以协会/代表处互设作为实质使馆。日台打工度假的受理、
    # 审查、发签全部由它执行，材料规格（照片尺寸、存款证明金额与时效）与窗口日程
    # 只在这里公布，外务省主源一概不写。不收进 A 级，这些字段就只能永久标「未能核实」。
    # 与 irishimmigration.ie 同理：非 .gov 域名，但确实是官方经办机构。
    "koryu.or.jp",
    # 荷兰移民与归化局（ind.nl）：荷兰执行移民法的唯一中央机构，签证与居留许可
    # 全部由它签发，荷兰外交部只管短期申根签。条件正文藏在国籍问答分流器里，
    # 只显示引导语的静态页面容易被误判成「官方没写」，须 POST 完整表单才返回。
    "ind.nl",
    # 奥地利：migration.gv.at 是联邦政府官方移民门户（不属于 .gv.at 这个
    # 泛域名片段，所以必须在白名单里点名）。红白红卡的积分表、费用、期限
    # 全部只在这一站与它的 FAQ 页上写，法规原文（NAG / AuslBG）只给框架。
    "migration.gv.at",
    # 瑞典移民局（migrationsverket.se）：瑞典所有居留许可的唯一受理机关。
    # 求职居留（第二周期毕业后最长 9 个月）、工作许可的薪资门槛（中位薪资的
    # 90%）只写在这一站，法条（utlänningslagen）不给这两个数字。
    "migrationsverket.se",
    # 挪威移民局（udi.no）：挪威居留与工作许可的唯一受理机关。技术工人的三条
    # 资格路径、80% 岗位下限、以及对中国等九国职业资格文件的真实性警示，
    # 都只写在 udi.no 上，法规原文不含这些操作口径。
    "udi.no",
    # 丹麦移民局（nyidanmark.dk）：丹麦居留与工作许可的官方办理门户，由
    # The Danish Immigration Service 与 SIRI 共同维护。打工度假的参与国名单
    # 只在这一页写（七个签约国，不含中国大陆），法条不含国别名单。
    "nyidanmark.dk",
    # 马耳他居留局（residencymalta.gov.mt）：数字游民居留许可的唯一受理与
    # 签发机构。收入门槛（2024-04-01 起 €42,000）、排除国名单、€300 行政费
    # 与 30 个工作日周期只写在这一站；域名含 .gov.mt 但不以 .gov 开头，故点名。
    "residencymalta.gov.mt",
    # 西班牙国家官方公报（boe.es）：西班牙法规与官收费标准的法定公布渠道。
    # 居留授权的费项编号与金额（如 Orden PJC/617/2025 的 2.1.6 = €10.94）只在
    # BOE 上有法律效力；部委页面只给流程，不给费率表。与德国
    # gesetze-im-internet.de（同样非 .gov 域名）的处理一致。
    "boe.es",
    # 意大利内政部移民门户（portaleimmigrazione.it）：居留许可费用表
    # （marca da bollo / 卡制作费 / 贡献金 / 邮局费）只在这一站的 Tabelle Costi
    # 上逐项列出，条文只写法源不给金额。域名不含 .gov 但确为内政部运营。
    "portaleimmigrazione.it",
    # 芬兰移民局（migri.fi）：芬兰居留许可的唯一受理与签发机构。毕业后求职
    # 居留的条件（学位/研究、5 年回溯、最长 2 年分 3 段、€800/月、无限制工作权）
    # 与费率表都只写在这一站，法条（ulkomaalaislaki）不给这些操作口径。
    # 与挪威 udi.no、瑞典 migrationsverket.se 同构。
    "migri.fi",
    # 冰岛移民局（island.is/o/directorate-of-immigration）：冰岛居留许可的
    # 官方发布渠道（冰岛把大量政府服务放在 island.is 这一个门户下，移民局
    # 是其下的一个机构分区）。毕业后求职居留的 18 个月上限、旧规 3 年已废止、
    # 以及费率表都只在这一站；法条（útlendingalög）不给这些操作数字。
    "island.is",
)

# B 级：项目本体国际组织官网
OFFICIAL_ORG_FRAGMENTS = (
    "iaeste.org", "iaeste.at", "iaeste.de",
    "aiesec.org",
    # 2026-12-07 新增 6 条（随首批高校/机构主办科研项目入库）：以下域名均为
    # 项目本体自己的官网——该项目的资格、窗口、资助只在本体官网公布，不存在
    # 政府或第三方一手来源。与 A 级白名单的点名逻辑同理：不收进 B 级，这类
    # 项目的字段就只能永久无 A/B 支撑。逐个核对如下：
    # mitacs.ca —— Mitacs 本体官网，Globalink 是其自有旗舰项目。
    "mitacs.ca",
    # caltech.edu —— SURF 由 Caltech 的 Student-Faculty Programs 办公室主办，
    # sfp.caltech.edu 是项目本体站点。
    "caltech.edu",
    # ista.ac.at —— ISTA 本体官网，Scientific Internship 是其自有项目
    #（页面位于 phd.pages.ista.ac.at 子域）。
    "ista.ac.at",
    # aalto.fi —— AScI 暑期科研由阿尔托大学 AScI 主办，aalto.fi 是学校本体官网。
    "aalto.fi",
    # vbc.ac.at —— 维也纳生物中心暑期学校本体站点（training.vbc.ac.at）。
    "vbc.ac.at",
    # hku.hk —— 港大暑期研究计划由港大研究生院主办（gradsch.hku.hk）。
    "hku.hk",
)

# C 级里可核验但非政府的那一类：高校官网。分出来不是为了提级，而是为了让
# 「学校页面」与「留学中介站」不再同为一句「C」——2026-11-01 实测
# ox.ac.uk 与 study-abroad.cn 都判 C，规则分不开二者，而这个区别会直接
# 影响读者对一条来源的信任程度。
#
# 学术界域名的组合是有限且稳定的（不像私立语言学校那样无限增长），
# 因此可以白名单，而不是去猜。
ACADEMIC_FRAGMENTS = (
    ".edu", ".ac.uk", ".edu.cn", ".edu.hk", ".edu.mo", ".edu.tw",
    ".ac.jp", ".ac.kr", ".ac.nz", ".edu.au", ".ac.at", ".edu.sg",
)

# 非法/需要标注 "publisher" 的模糊来源名
VAGUE_PUBLISHERS = {
    "公开资料", "网络资料", "互联网", "综合", "不详", "未知",
    "public sources", "various", "unknown", "n/a",
}

# 含糊词后面常见的「包装后缀」：公开资料 + 汇编 = 仍然只是「公开资料」。
# 只认这几个固定后缀，是为了不把「中国综合开发研究院」这类真实机构名误伤成模糊来源。
_VAGUE_SUFFIXES = ("汇编", "汇总", "整理", "合集", "摘编", "资料", "来源", "compilation", "collection")


def is_vague_publisher(publisher):
    """判断某个 publisher 是否只是「来源不明」的包装说法。

    旧实现是 ``publisher.lower() in VAGUE_PUBLISHERS``，属于精确匹配：
    ``ie-working-holiday-authorisation`` 的 sources[1] 写的是「公开资料汇编」，
    多两个字就绕过了拦截。这正是「含糊表述被伪装成正式来源」的典型形态。
    """
    if not isinstance(publisher, str):
        return False
    # 比较前统一去掉空格与大小写，否则 "Public Sources" 也匹配不上
    p = publisher.strip().lower().replace(" ", "")
    if not p:
        return False
    for vague in VAGUE_PUBLISHERS:
        v = vague.replace(" ", "")
        if p == v:
            return True
        if p.startswith(v) and p[len(v):] in _VAGUE_SUFFIXES:
            return True
    return False


def classify_source(url):
    """把来源 URL 分级为 A / B / C / D。

    A = 政府/使领馆/移民局/官方法规库
    B = 项目本体国际组织官网
    C = 高校官网（可核验机构）/ 其他第三方 —— 不单独支撑硬性判定
    D = 百科、自媒体、商业博客、来源不明 —— 不允许作为 source

    高校与普通第三方都返回 "C"，但 ``describe_source_grade()`` 会把两者
    分开说明，避免「学校页面」与「留学中介站」在文档里是同一个词。
    """
    if not isinstance(url, str):
        return "D"
    u = url.lower()
    for bad in FORBIDDEN_SOURCE_DOMAINS:
        if bad in u:
            return "D"
    for frag in OFFICIAL_GOV_FRAGMENTS:
        if frag in u:
            return "A"
    for frag in OFFICIAL_ORG_FRAGMENTS:
        if frag in u:
            return "B"
    return "C"


def is_academic_source(url):
    """高校官网判定。只用于给 C 级加一层说明，不改变分级结果。

    必须按主机名后缀匹配，不能对整条 URL 做子串判断：
    ``.edu`` 这个片段的子串也会命中 ``education.com`` 与
    ``educationaltesting.org``，那样任何带 edu 开头的商业站都会被当成高校。
    """
    if not isinstance(url, str):
        return False
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    for frag in ACADEMIC_FRAGMENTS:
        # frag 形如 ".edu" / ".ac.uk"：要求命中的是完整域名标签边界
        if host.endswith(frag):
            return True
    return False


def describe_source_grade(url):
    """给文档与前端用的可读分级：C 级再分「高校」与「其他第三方」。"""
    g = classify_source(url)
    if g == "C" and is_academic_source(url):
        return "C-academic"
    return g


def grade_label(grade):
    """分级 → 一句中文说明。供 gen_sources 与测试共用，避免两处措辞漂移。"""
    return {
        "A": "A · 政府/法律",
        "B": "B · 项目本体组织",
        "C-ACADEMIC": "C · 高校官网",
        "C": "C · 其他第三方",
        "D": "D · 禁用作依据",
    }.get(grade.upper(), "?")


def _check_sources_quality(rep, fname, doc):
    """来源质量检查：拦截 D 级来源，并确保每个 program 至少有一条 A/B 级来源。"""
    sources = doc.get("sources")
    if not isinstance(sources, list) or not sources:
        return

    grades = []
    for i, src in enumerate(sources):
        if not isinstance(src, dict):
            continue
        url = src.get("url", "")
        publisher = (src.get("publisher") or "").strip()
        g = classify_source(url)
        grades.append(g)

        # D 级来源 —— 直接报错
        if g == "D":
            rep.error(
                fname, f"sources[{i}].url",
                f"来源不可信（D 级）：{url} —— 本项目承诺「可追溯至官方来源」，"
                f"禁止使用百科/自媒体/商业博客作为数据来源。请替换为官方页面。"
            )

        # publisher 含糊 —— 报错
        if is_vague_publisher(publisher):
            rep.error(
                fname, f"sources[{i}].publisher",
                f"来源出版方含糊（'{publisher}'），须填写具体机构名称（如 Ministry of Foreign Affairs of Japan）"
            )

        # 声称 primary 却不是 A 级 —— 告警
        if src.get("type") == "primary" and g not in ("A", "B"):
            rep.warn(
                fname, f"sources[{i}].type",
                f"标注为 primary 但域名可信度为 {g} 级：{url} —— 确认这是否真的是官方一手来源"
            )

    # 至少要有一条 A 或 B 级来源，否则该 program 的资格断言无官方支撑
    if grades and not any(g in ("A", "B") for g in grades):
        rep.error(
            fname, "sources",
            "缺少 A/B 级官方来源：每个项目的资格断言必须至少有一条政府或项目本体官方来源支撑"
        )


# ---------------------------------------------------------------------------
# 报告容器
# ---------------------------------------------------------------------------

class Report:
    def __init__(self):
        self.errors = []      # (file, field, message)
        self.warnings = []    # (file, field, message)
        self.info = []        # (file, field, message)
        self.link_results = []  # (program_id, url, status, detail, field)
        self.files_checked = 0
        self.programs_checked = 0

    def error(self, f, field, msg):
        self.errors.append((f, field, msg))

    def warn(self, f, field, msg):
        self.warnings.append((f, field, msg))

    def note(self, f, field, msg):
        self.info.append((f, field, msg))

    @property
    def ok(self):
        return len(self.errors) == 0


# ---------------------------------------------------------------------------
# 基础校验器
# ---------------------------------------------------------------------------

def check_date(rep, fname, field, value):
    if not isinstance(value, str):
        rep.error(fname, field, f"日期必须是字符串，实际为 {type(value).__name__}")
        return False
    if not DATE_RE.match(value):
        rep.error(fname, field, f"日期格式必须为 YYYY-MM-DD，实际为 '{value}'")
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        rep.error(fname, field, f"日期值无效：'{value}'")
        return False
    return True


def check_url(rep, fname, field, value):
    if not isinstance(value, str):
        rep.error(fname, field, f"URL 必须是字符串，实际为 {type(value).__name__}")
        return False
    if not URL_RE.match(value):
        rep.error(fname, field, f"URL 必须以 http:// 或 https:// 开头，实际为 '{value}'")
        return False
    return True


def check_enum(rep, fname, field, value, allowed):
    if value not in allowed:
        rep.error(
            fname, field,
            f"非法枚举值 '{value}'，允许值：{sorted(allowed)}"
        )
        return False
    return True


def check_required(rep, fname, obj, keys, prefix="",
                   nullable=("quota", "open_date", "close_date")):
    """检查 obj 是否包含全部 keys，返回缺失列表"""
    missing = []
    for k in keys:
        if k not in obj:
            missing.append(f"{prefix}{k}")
            rep.error(fname, f"{prefix}{k}", "缺少必填字段")
        elif obj[k] is None and k not in nullable:
            rep.error(fname, f"{prefix}{k}", "字段值不得为 null")
    return missing


# ---------------------------------------------------------------------------
# note 卫生软警告（格 2-8）
# ---------------------------------------------------------------------------

def _iter_string_fields(obj, path=""):
    """递归遍历 doc，产出 (字段路径, 字符串值)。

    路径口径与 scan_notes.py 一致：对象键以 . 连接，数组下标写作 [i]。
    """
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _iter_string_fields(v, f"{path}.{k}" if path else k)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _iter_string_fields(v, f"{path}[{i}]")
    elif isinstance(obj, str):
        yield path, obj


def _check_note_hygiene(rep, fname, doc):
    """note 维护词 / 超长软警告（格 2-8）：只警告不报错，退出码不受影响。

    逐条点名（条目 id + 字段路径 + 命中词），保鲜轮回执附这份清单逐条处置：
    真维护叙事改写为结论句或迁档，正常语境误报在回执里标注保留理由。
    claim 字段不在本检查口径内（限长已由格 2-5 / 2-6 单独清完，口径分开）。
    """
    prog = doc.get("program", {})
    pid = prog.get("id", "?") if isinstance(prog, dict) else "?"
    for path, val in _iter_string_fields(doc):
        if not NOTE_PATH_RE.search(path):
            continue
        hits = [w for w in NOTE_MAINTENANCE_WORDS if w in val]
        if hits:
            rep.warn(
                fname, path,
                f"条目 {pid} 的 {path} 含维护过程词「{'、'.join(hits)}」："
                f"note 应只写结论，维护叙事请改写或迁入维护档案（软警告，不拦截）"
            )
        if len(val) > NOTE_LENGTH_LIMIT:
            rep.warn(
                fname, path,
                f"条目 {pid} 的 {path} 过长（{len(val)} 字 > {NOTE_LENGTH_LIMIT} 字）："
                f"超长 note 多为维护流水未裁，请裁句或迁档（软警告，不拦截）"
            )


# ---------------------------------------------------------------------------
# 主校验逻辑
# ---------------------------------------------------------------------------

def validate_program(rep, fname, doc):
    """校验单个项目文件"""
    p = fname

    # --- 顶层必填 ---
    top_required = [
        "schema_version", "program", "eligibility", "timeline",
        "documents", "steps", "sources", "last_verified",
    ]
    check_required(rep, p, doc, top_required)

    if "schema_version" in doc and doc["schema_version"] != "0.1.0":
        rep.error(p, "schema_version",
                  f"schema 版本不匹配：期望 '0.1.0'，实际 '{doc['schema_version']}'")

    if "last_verified" in doc:
        check_date(rep, p, "last_verified", doc["last_verified"])
        _check_staleness(rep, p, "last_verified", doc["last_verified"])

    # --- program ---
    prog = doc.get("program", {})
    if not isinstance(prog, dict):
        rep.error(p, "program", "必须是对象")
    else:
        req = ["id", "name", "name_en", "country", "country_code",
               "region", "program_type", "official_url"]
        check_required(rep, p, prog, req, prefix="program.")

        pid = prog.get("id", "?")
        if "id" in prog and not ID_RE.match(str(prog["id"])):
            rep.error(p, "program.id",
                      f"必须为小写连字符格式（如 au-462-work-holiday），实际 '{prog['id']}'")

        if "country_code" in prog and not COUNTRY_CODE_RE.match(str(prog["country_code"])):
            rep.error(p, "program.country_code",
                      f"必须为 2 位大写国家代码，实际 '{prog['country_code']}'")

        if "region" in prog:
            check_enum(rep, p, "program.region", prog["region"], VALID_REGIONS)

        if "program_type" in prog:
            check_enum(rep, p, "program.program_type", prog["program_type"],
                       VALID_PROGRAM_TYPES)

        if "official_url" in prog:
            check_url(rep, p, "program.official_url", prog["official_url"])

        if "tags" in prog:
            if not isinstance(prog["tags"], list):
                rep.error(p, "program.tags", "必须是数组")
            else:
                for t in prog["tags"]:
                    if t not in VALID_TAGS:
                        rep.error(p, "program.tags", f"非法标签 '{t}'")

        if "summary" in prog and len(str(prog["summary"])) > 500:
            rep.warn(p, "program.summary",
                     f"简介过长（{len(str(prog['summary']))} 字符），建议 200 字以内")

    # --- eligibility ---
    elig = doc.get("eligibility", {})
    if not isinstance(elig, dict):
        rep.error(p, "eligibility", "必须是对象")
    else:
        req = ["passport_types", "age", "education", "language",
               "funds", "other_requirements"]
        check_required(rep, p, elig, req, prefix="eligibility.")

        # 护照类型 —— 最关键字段
        pt = elig.get("passport_types", {})
        if isinstance(pt, dict):
            if "mainland_china" not in pt:
                rep.error(p, "eligibility.passport_types",
                          "必须包含 mainland_china 字段（这是本数据集的核心字段）")
            for k in ("mainland_china", "hong_kong_china", "taiwan_china"):
                if k in pt:
                    check_enum(rep, p, f"eligibility.passport_types.{k}",
                               pt[k], VALID_ELIGIBILITY_STATUS)
        elif "passport_types" in elig:
            rep.error(p, "eligibility.passport_types", "必须是对象")

        # 年龄
        age = elig.get("age", {})
        if isinstance(age, dict):
            # min/max 的 null 表示「官方未写明下限/上限」，不是漏填，故容忍 null
            check_required(rep, p, age, ["min", "max", "note"], prefix="eligibility.age.",
                           nullable=("min", "max"))
            if "min" in age and "max" in age:
                try:
                    lo = None if age["min"] is None else int(age["min"])
                    hi = None if age["max"] is None else int(age["max"])
                except (TypeError, ValueError):
                    rep.error(p, "eligibility.age", "min/max 必须是整数")
                else:
                    # 任一为 null 即无界，大小比较无意义
                    if lo is not None and hi is not None and lo > hi:
                        rep.error(p, "eligibility.age",
                                  f"min({age['min']}) 不得大于 max({age['max']})")

        # 学历
        edu = elig.get("education", {})
        if isinstance(edu, dict):
            check_required(rep, p, edu, ["minimum_level", "note"],
                           prefix="eligibility.education.")
            if "minimum_level" in edu:
                check_enum(rep, p, "eligibility.education.minimum_level",
                           edu["minimum_level"], VALID_EDUCATION_LEVELS)
            # 教育路径（P3）：并列路径必须显式、可枚举，且每条要有方向性
            paths = edu.get("paths")
            if paths is not None:
                if not isinstance(paths, list) or not paths:
                    rep.error(p, "eligibility.education.paths",
                              "paths 必须是非空数组（要不就别写这个字段）")
                else:
                    for i, path in enumerate(paths):
                        where = f"eligibility.education.paths[{i}]"
                        if not isinstance(path, dict):
                            rep.error(p, where, "每条路径必须是对象")
                            continue
                        if "level" in path:
                            check_enum(rep, p, where + ".level", path["level"],
                                       VALID_EDUCATION_LEVELS)
                        if "enrollment" in path:
                            check_enum(rep, p, where + ".enrollment",
                                       path["enrollment"], VALID_ENROLLMENT_STATES)
                        for key in ("min_years_experience", "min_months"):
                            if key in path and not isinstance(path[key], (int, float)):
                                rep.error(p, f"{where}.{key}", "必须是数字")
                        gw = path.get("graduated_within_months")
                        if gw is not None and (not isinstance(gw, int) or gw < 1):
                            rep.error(p, where + ".graduated_within_months",
                                      "必须是 ≥1 的整数（月）")
                        er = path.get("experience_region")
                        if er is not None and er not in ("outside", "any"):
                            rep.error(p, where + ".experience_region",
                                      f"非法取值 '{er}'，允许：outside / any")
                        pd = path.get("min_duration")
                        if pd is not None:
                            if not isinstance(pd, dict):
                                rep.error(p, where + ".min_duration", "必须是对象")
                            else:
                                if "unit" in pd:
                                    check_enum(rep, p, where + ".min_duration.unit",
                                               pd["unit"], VALID_DURATION_UNITS)
                                pv = pd.get("value")
                                if not isinstance(pv, (int, float)) or pv <= 0:
                                    rep.error(p, where + ".min_duration.value",
                                              "必须是正数")
            # 单路径简写：有 paths 时不再读它们，但写了就得是合法值
            if "enrollment_required" in edu:
                check_enum(rep, p, "eligibility.education.enrollment_required",
                           edu["enrollment_required"], VALID_ENROLLMENT_STATES)
            if "duration_required" in edu and not isinstance(edu["duration_required"], bool):
                rep.error(p, "eligibility.education.duration_required", "必须是布尔值")
            md = edu.get("min_duration")
            if md is not None:
                if not isinstance(md, dict):
                    rep.error(p, "eligibility.education.min_duration", "必须是对象")
                else:
                    if "unit" in md:
                        check_enum(rep, p, "eligibility.education.min_duration.unit",
                                   md["unit"], VALID_DURATION_UNITS)
                    v = md.get("value")
                    if not isinstance(v, (int, float)) or v <= 0:
                        rep.error(p, "eligibility.education.min_duration.value",
                                  "必须是正数")
            # 「有要求无数字」必须显式登记，否则引擎无从区分「没有这条」与
            # 「有这条但没查」。反过来 min_duration 在而 duration_required 没写
            # 也可以（引擎按「有数字即有要求」处理），所以只查一个方向。
            if edu.get("duration_required") is True and md is None:
                rep.warn(p, "eligibility.education.min_duration",
                         "duration_required=true 但没登记 min_duration：引擎会判 "
                         "edu_duration_unknown（silent）。这是合法状态（如实说不知道），"
                         "但如果官方数字查得到，应当补上")

        # 语言
        lang = elig.get("language", {})
        if isinstance(lang, dict):
            check_required(rep, p, lang, ["required", "note"],
                           prefix="eligibility.language.")
            if not isinstance(lang.get("required"), bool):
                rep.error(p, "eligibility.language.required", "必须是布尔值")
            for i, t in enumerate(lang.get("tests", [])):
                if not isinstance(t, dict):
                    rep.error(p, f"eligibility.language.tests[{i}]", "必须是对象")
                    continue
                check_required(rep, p, t, ["test", "min_score", "validity_months"],
                               prefix=f"eligibility.language.tests[{i}].")
                if "test" in t and t["test"] not in VALID_LANGUAGE_TESTS:
                    rep.error(p, f"eligibility.language.tests[{i}].test",
                              f"非法考试类型 '{t['test']}'")

        # 资金
        funds = elig.get("funds", {})
        if isinstance(funds, dict):
            check_required(rep, p, funds, ["required", "note"],
                           prefix="eligibility.funds.")
            if not isinstance(funds.get("required"), bool):
                rep.error(p, "eligibility.funds.required", "必须是布尔值")
            amt = funds.get("amount")
            if isinstance(amt, dict):
                _check_money(rep, p, "eligibility.funds.amount", amt)

        # 其他要求
        others = elig.get("other_requirements", [])
        if not isinstance(others, list):
            rep.error(p, "eligibility.other_requirements", "必须是数组")
        else:
            for i, o in enumerate(others):
                if not isinstance(o, dict):
                    rep.error(p, f"eligibility.other_requirements[{i}]", "必须是对象")
                    continue
                check_required(rep, p, o, ["type", "required", "note"],
                               prefix=f"eligibility.other_requirements[{i}].")
                if "type" in o and o["type"] not in VALID_REQUIREMENT_TYPES:
                    rep.error(p, f"eligibility.other_requirements[{i}].type",
                              f"非法类型 '{o['type']}'，允许值：{sorted(VALID_REQUIREMENT_TYPES)}")

    # --- timeline ---
    tl = doc.get("timeline", {})
    if not isinstance(tl, dict):
        rep.error(p, "timeline", "必须是对象")
    else:
        check_required(rep, p, tl, ["mechanism", "quota_status", "quota", "quota_note", "windows"],
                       prefix="timeline.")
        if "mechanism" in tl:
            check_enum(rep, p, "timeline.mechanism", tl["mechanism"], VALID_MECHANISMS)

        # 配额四态：空值语义必须显式，禁止用 null 兼职「无配额 / 未公布 / 还没查」。
        # 旧口径下 quota=null 同时表示这三种意思，读的人无法区分，也无法据此排待办。
        if "quota_status" in tl:
            _check_quota(rep, p, tl, doc)

        _check_schedule(rep, p, tl)

        windows = tl.get("windows", [])
        if not isinstance(windows, list):
            rep.error(p, "timeline.windows", "必须是数组")
        elif len(windows) == 0:
            rep.error(p, "timeline.windows", "至少需要 1 个时间窗口记录")
        else:
            years_seen = set()
            for i, w in enumerate(windows):
                if not isinstance(w, dict):
                    rep.error(p, f"timeline.windows[{i}]", "必须是对象")
                    continue
                check_required(rep, p, w, ["year", "status", "note"],
                               prefix=f"timeline.windows[{i}].")
                if "status" in w:
                    check_enum(rep, p, f"timeline.windows[{i}].status",
                               w["status"], VALID_WINDOW_STATUS)
                for dk in ("open_date", "close_date", "draw_period_end"):
                    if dk in w and w[dk] is not None:
                        check_date(rep, p, f"timeline.windows[{i}].{dk}", w[dk])
                y = w.get("year")
                if isinstance(y, int):
                    if y in years_seen:
                        rep.warn(p, f"timeline.windows[{i}]",
                                 f"年份 {y} 重复出现，请确认是否有意为之")
                    years_seen.add(y)

        for i, fee in enumerate(tl.get("fees", [])):
            if not isinstance(fee, dict):
                rep.error(p, f"timeline.fees[{i}]", "必须是对象")
                continue
            check_required(rep, p, fee, ["item", "amount"],
                           prefix=f"timeline.fees[{i}].")
            if isinstance(fee.get("amount"), dict):
                _check_money(rep, p, f"timeline.fees[{i}].amount", fee["amount"])

    # --- documents ---
    docs = doc.get("documents", [])
    if not isinstance(docs, list):
        rep.error(p, "documents", "必须是数组")
    elif len(docs) == 0:
        rep.error(p, "documents", "至少需要 1 项材料")
    else:
        for i, d in enumerate(docs):
            if not isinstance(d, dict):
                rep.error(p, f"documents[{i}]", "必须是对象")
                continue
            check_required(rep, p, d, ["name", "required"], prefix=f"documents[{i}].")
            if not isinstance(d.get("required"), bool):
                rep.error(p, f"documents[{i}].required", "必须是布尔值")

    # --- steps ---
    steps = doc.get("steps", [])
    if not isinstance(steps, list):
        rep.error(p, "steps", "必须是数组")
    elif len(steps) == 0:
        rep.error(p, "steps", "至少需要 1 个步骤")
    else:
        numbers = []
        for i, s in enumerate(steps):
            if not isinstance(s, dict):
                rep.error(p, f"steps[{i}]", "必须是对象")
                continue
            check_required(rep, p, s, ["step_no", "title", "description"],
                           prefix=f"steps[{i}].")
            if "step_no" in s:
                if not isinstance(s["step_no"], int):
                    rep.error(p, f"steps[{i}].step_no", "必须是整数")
                else:
                    numbers.append(s["step_no"])
                if "official_link" in s and s["official_link"] is not None:
                    check_url(rep, p, f"steps[{i}].official_link", s["official_link"])
        if numbers and numbers != list(range(1, len(numbers) + 1)):
            rep.error(p, "steps",
                      f"step_no 必须从 1 连续递增，实际：{numbers}")

    # --- work_conditions ---
    wc = doc.get("work_conditions")
    if wc is not None:
        if not isinstance(wc, dict):
            rep.error(p, "work_conditions", "必须是对象")
        elif "restricted_occupations" in wc and not isinstance(wc["restricted_occupations"], list):
            rep.error(p, "work_conditions.restricted_occupations", "必须是数组")

    # --- risks ---
    risks = doc.get("risks")
    if risks is not None:
        if not isinstance(risks, list):
            rep.error(p, "risks", "必须是数组")
        else:
            for i, r in enumerate(risks):
                if not isinstance(r, dict):
                    rep.error(p, f"risks[{i}]", "必须是对象")
                    continue
                check_required(rep, p, r, ["level", "description"], prefix=f"risks[{i}].")
                if "level" in r:
                    check_enum(rep, p, f"risks[{i}].level", r["level"], VALID_RISK_LEVELS)

    # --- sources ---
    srcs = doc.get("sources", [])
    if not isinstance(srcs, list):
        rep.error(p, "sources", "必须是数组")
    elif len(srcs) == 0:
        rep.error(p, "sources", "至少需要 1 条来源（这是本数据集的核心要求）")
    else:
        has_primary = False
        for i, s in enumerate(srcs):
            if not isinstance(s, dict):
                rep.error(p, f"sources[{i}]", "必须是对象")
                continue
            check_required(rep, p, s, ["type", "name", "url", "last_verified"],
                           prefix=f"sources[{i}].")
            if s.get("type") == "primary":
                has_primary = True
            elif s.get("type") == "secondary":
                pass
            elif "type" in s:
                rep.error(p, f"sources[{i}].type",
                          f"必须是 'primary' 或 'secondary'，实际 '{s['type']}'")

            if "url" in s:
                check_url(rep, p, f"sources[{i}].url", s["url"])
            if "last_verified" in s:
                check_date(rep, p, f"sources[{i}].last_verified", s["last_verified"])

        if not has_primary:
            rep.error(p, "sources",
                      "至少需要 1 条 primary（官方一手）来源。二手来源不能作为唯一依据。")

        # 来源可信度分级检查（拦截百科/自媒体/商业博客）
        _check_sources_quality(rep, p, doc)

    # --- 跨字段一致性 ---
    _check_consistency(rep, p, doc)

    # --- note 卫生软警告（格 2-8，只警告不拦截） ---
    _check_note_hygiene(rep, p, doc)

    # --- 深度补全字段（批三，C1–C4：可选，出现时格式强制） ---
    _check_depth_fields(rep, p, doc)


def _check_quota(rep, fname, tl, doc):
    """配额四态的结构与证据约束。

    这一段的立场：`quota_status` 是一个**断言**，不是备注。
    凡断言「有配额」「无配额」「官方未公布」，都必须指得出一条本项目已有的官方来源；
    指不出来的一律只能是 `unverified`。否则「无配额」会变成「我懒得查」的写法，
    而读者会把它当成事实去规划。
    """
    status = tl.get("quota_status")
    if not isinstance(status, str) or status not in VALID_QUOTA_STATUS:
        rep.error(fname, "timeline.quota_status",
                  f"非法配额状态 '{status}'，允许值：{sorted(VALID_QUOTA_STATUS)}")
        return

    quota = tl.get("quota")
    source = tl.get("quota_source")
    basis = tl.get("quota_basis")
    note = tl.get("quota_note")

    # 所有四态都要求 quota_note 有实质内容：一个只写「无」的 note 等于没写。
    if not isinstance(note, str) or len(note.strip()) < 8:
        rep.error(fname, "timeline.quota_note",
                  "缺少配额说明（至少 8 个字符）。四态都必须写清依据或缺口，不能留空。")

    # 只有 capped 有数字；其余三态残留数字意味着状态与数值自相矛盾。
    if status == "capped":
        if not isinstance(quota, int) or isinstance(quota, bool) or quota < 1:
            rep.error(fname, "timeline.quota",
                      f"quota_status=capped 时必须给出正整数配额，实际 {quota!r}")
        if basis not in VALID_QUOTA_BASIS:
            rep.error(fname, "timeline.quota_basis",
                      f"quota_status=capped 时必须声明配额口径 {sorted(VALID_QUOTA_BASIS)}，"
                      f"实际 {basis!r}")
    else:
        if quota is not None:
            rep.error(fname, "timeline.quota",
                      f"quota_status={status} 时 quota 必须为 null，实际 {quota!r}——"
                      f"没核实到数字却填了数字，或已确认无上限却还留着数字")
        if basis is not None:
            rep.error(fname, "timeline.quota_basis",
                      f"quota_status={status} 时不应填写 quota_basis（口径只对有数字的配额有意义）")

    # 证据：capped / no_quota / not_published 都必须指到本项目已有的来源。
    # 指向一条 sources[] 里不存在的 URL，等于凭空造证据，必须拦下。
    if status == "unverified":
        if source is not None:
            rep.error(fname, "timeline.quota_source",
                      "quota_status=unverified 时不应填写 quota_source——"
                      "有来源就不叫未核实了，请改判为 capped / no_quota / not_published")
        return

    if not source:
        rep.error(fname, "timeline.quota_source",
                  f"quota_status={status} 必须给出 quota_source（支撑该结论的官方来源 URL）")
        return

    src_urls = {
        s.get("url") for s in (doc.get("sources") or [])
        if isinstance(s, dict) and s.get("url")
    }
    if source not in src_urls:
        rep.error(fname, "timeline.quota_source",
                  f"quota_source 不在本项目 sources[] 里：{source}。"
                  f"配额结论必须由已有来源支撑，而不是另开一条无法核对的链接。")
        return

    # 来源本身还必须是 primary：二手来源不足以支撑「无名额上限」这种排除性断言。
    for s in doc.get("sources") or []:
        if isinstance(s, dict) and s.get("url") == source:
            if s.get("type") != "primary":
                rep.error(fname, "timeline.quota_source",
                          f"quota_source 指向的是一条 {s.get('type')} 来源。"
                          f"配额结论须由 primary 官方来源支撑。")
            break


def _check_schedule(rep, fname, tl):
    """窗口日历：校验「确定性」这条纪律。

    这是整块日历最容易被注水的地方——写一个看起来合理的日期，读者无法分辨
    它是官方写的还是猜的。所以规则是硬的：推断（inferred）不许携带具体日期。
    """
    sch = tl.get("schedule")
    if sch is None:
        return
    if not isinstance(sch, dict):
        rep.error(fname, "timeline.schedule", "必须是对象")
        return

    check_required(rep, fname, sch, ["type", "status", "date_confidence", "lead_time_days", "note"],
                   prefix="timeline.schedule.")

    typ = sch.get("type")
    status = sch.get("status")
    conf = sch.get("date_confidence")
    open_d = sch.get("open_date")
    close_d = sch.get("close_date")
    lead = sch.get("lead_time_days")
    note = sch.get("note")

    if typ is not None:
        check_enum(rep, fname, "timeline.schedule.type", typ, VALID_SCHEDULE_TYPE)
    if status is not None:
        check_enum(rep, fname, "timeline.schedule.status", status, VALID_SCHEDULE_STATUS)
    if conf is not None:
        check_enum(rep, fname, "timeline.schedule.date_confidence", conf, VALID_DATE_CONFIDENCE)

    if not isinstance(note, str) or len(note.strip()) < 8:
        rep.error(fname, "timeline.schedule.note",
                  "缺少判断依据（至少 8 个字符）。日期从哪来、lead_time_days 为什么取这个数，都要写清。")

    if not isinstance(lead, int) or isinstance(lead, bool) or lead < 0 or lead > 365:
        rep.error(fname, "timeline.schedule.lead_time_days",
                  f"必须是 0–365 的整数，实际 {lead!r}")

    # 核心纪律：具体日期只能由 confirmed 携带。
    if conf in ("inferred", "unknown"):
        for field, val in (("open_date", open_d), ("close_date", close_d)):
            if val is not None:
                rep.error(fname, f"timeline.schedule.{field}",
                          f"date_confidence={conf} 时不得填写具体日期（{val}）。"
                          f"推断或未知都必须留 null，把规律写进 cycle_note / next_window_hint。")

    if conf == "confirmed" and typ == "rolling":
        rep.error(fname, "timeline.schedule.date_confidence",
                  "rolling 类项目没有开放/截止日期，不应标 confirmed（它不需要日期就是确定的）")

    # annual_cycle + inferred 必须给出往年序列，否则「规律」两个字没有依据。
    if typ == "annual_cycle" and conf == "inferred":
        cyc = sch.get("cycle_note")
        if not cyc or len(str(cyc).strip()) < 8:
            rep.error(fname, "timeline.schedule.cycle_note",
                      "annual_cycle 且推断时，必须写下往年实际日期序列作为依据")

    # rolling / no_window 不该有具体日期——它们本来就没有窗口。
    if typ in ("rolling", "no_window") and (open_d or close_d):
        rep.error(fname, "timeline.schedule",
                  f"type={typ} 的项目不应填写 open_date / close_date")

    # 日期格式还要单独校验（check_required 不管这些可选字段）
    for field, val in (("open_date", open_d), ("close_date", close_d)):
        if val is not None:
            check_date(rep, fname, f"timeline.schedule.{field}", val)

    if open_d and close_d and isinstance(open_d, str) and isinstance(close_d, str):
        try:
            if datetime.strptime(close_d, "%Y-%m-%d") < datetime.strptime(open_d, "%Y-%m-%d"):
                rep.error(fname, "timeline.schedule.close_date",
                          f"截止日 {close_d} 早于开放日 {open_d}")
        except ValueError:
            pass  # 格式错误已由 check_date 报过


def _check_money(rep, fname, field, amt):
    if "local_amount" not in amt:
        rep.error(fname, field, "缺少 local_amount")
    elif not isinstance(amt["local_amount"], (int, float)):
        rep.error(fname, f"{field}.local_amount", "必须是数字")
    elif amt["local_amount"] < 0:
        rep.error(fname, f"{field}.local_amount", "不得为负数")

    if "currency" not in amt:
        rep.error(fname, field, "缺少 currency")
    elif amt["currency"] not in VALID_CURRENCIES:
        rep.error(fname, f"{field}.currency",
                  f"非法币种 '{amt['currency']}'，允许值：{sorted(VALID_CURRENCIES)}")

    if "cny_estimate" in amt and not isinstance(amt["cny_estimate"], (int, float)):
        rep.error(fname, f"{field}.cny_estimate", "必须是数字")


def _check_staleness(rep, fname, field, date_str):
    """检查数据是否过旧

    容错：CI runner 以 UTC 计算 ``date.today()``，而维护者常按本地时区记录
    ``last_verified``。两者在 GMT+8 深夜相差一天，会导致合法的核实日期被误判为
    「在未来」。故超前 ``FUTURE_TOLERANCE_DAYS`` 天以内不作处理。
    """
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return
    age = (date.today() - d).days
    if age > STALE_DAYS:
        rep.warn(fname, field,
                 f"数据距今已 {age} 天（>{STALE_DAYS} 天），建议重新核实官方来源")
    elif age < -FUTURE_TOLERANCE_DAYS:
        rep.error(fname, field,
                  f"核实日期在未来（{date_str}，超前 {-age} 天），可能填写错误")


def _check_depth_fields(rep, fname, doc):
    """批三深度字段（C1–C4）：可选字段，出现时格式强制，缺失不报错"""
    tc = doc.get("total_cost")
    if tc is not None:
        if not isinstance(tc, dict):
            rep.error(fname, "total_cost", "必须是对象")
        else:
            rng = tc.get("range_cny")
            if rng is None:
                rep.error(fname, "total_cost.range_cny",
                          "total_cost 存在时 range_cny 必填")
            elif not isinstance(rng, dict):
                rep.error(fname, "total_cost.range_cny", "必须是对象")
            else:
                lo, hi = rng.get("min"), rng.get("max")
                for k, v in (("min", lo), ("max", hi)):
                    if not isinstance(v, (int, float)) or isinstance(v, bool):
                        rep.error(fname, f"total_cost.range_cny.{k}", "必须是数字")
                    elif v < 0:
                        rep.error(fname, f"total_cost.range_cny.{k}", "不得为负数")
                if (isinstance(lo, (int, float)) and not isinstance(lo, bool)
                        and isinstance(hi, (int, float)) and not isinstance(hi, bool)
                        and lo > hi):
                    rep.error(fname, "total_cost.range_cny",
                              f"min({lo}) 不得大于 max({hi})")
            if "items_note" in tc and not isinstance(tc["items_note"], str):
                rep.error(fname, "total_cost.items_note", "必须是字符串")

    ib = doc.get("income_baseline")
    if ib is not None:
        if not isinstance(ib, dict):
            rep.error(fname, "income_baseline", "必须是对象")
        elif not ib:
            rep.error(fname, "income_baseline",
                      "空对象没有意义：要不就别写这个字段")
        else:
            if "hourly_min" in ib:
                if isinstance(ib["hourly_min"], dict):
                    _check_money(rep, fname, "income_baseline.hourly_min",
                                 ib["hourly_min"])
                else:
                    rep.error(fname, "income_baseline.hourly_min", "必须是金额对象")
            if "basis_year" in ib and not isinstance(ib["basis_year"], int):
                rep.error(fname, "income_baseline.basis_year", "必须是整数年份")
            if "note" in ib and not isinstance(ib["note"], str):
                rep.error(fname, "income_baseline.note", "必须是字符串")

    fa = doc.get("funding_amount")
    if fa is not None:
        if not isinstance(fa, dict):
            rep.error(fname, "funding_amount", "必须是对象")
        else:
            if "amount" not in fa:
                rep.error(fname, "funding_amount.amount",
                          "funding_amount 存在时 amount 必填")
            elif isinstance(fa["amount"], dict):
                _check_money(rep, fname, "funding_amount.amount", fa["amount"])
            else:
                rep.error(fname, "funding_amount.amount", "必须是金额对象")
            if "period" in fa:
                check_enum(rep, fname, "funding_amount.period", fa["period"],
                           VALID_FUNDING_PERIODS)
            if "note" in fa and not isinstance(fa["note"], str):
                rep.error(fname, "funding_amount.note", "必须是字符串")

    nwc = doc.get("next_window_certainty")
    if nwc is not None:
        if not isinstance(nwc, dict):
            rep.error(fname, "next_window_certainty", "必须是对象")
        else:
            if "state" not in nwc:
                rep.error(fname, "next_window_certainty.state",
                          "next_window_certainty 存在时 state 必填")
            else:
                check_enum(rep, fname, "next_window_certainty.state",
                           nwc["state"], VALID_CERTAINTY_STATES)
                # C2 口径：推定必须给官宣预计时点，否则「推定」只是一句空话
                if nwc["state"] == "inferred" and not nwc.get("expected_announcement"):
                    rep.error(fname, "next_window_certainty.expected_announcement",
                              "state=inferred 时必须给官宣预计时点（深度标准 C2）")
            if ("expected_announcement" in nwc
                    and not isinstance(nwc["expected_announcement"], str)):
                rep.error(fname, "next_window_certainty.expected_announcement",
                          "必须是字符串")

    epd = doc.get("entry_portal_direct")
    if epd is not None:
        if not isinstance(epd, dict):
            rep.error(fname, "entry_portal_direct", "必须是对象")
        else:
            if "url" not in epd:
                rep.error(fname, "entry_portal_direct.url",
                          "entry_portal_direct 存在时 url 必填")
            else:
                check_url(rep, fname, "entry_portal_direct.url", epd["url"])
            if "label" in epd and not isinstance(epd["label"], str):
                rep.error(fname, "entry_portal_direct.label", "必须是字符串")

    pts = doc.get("points_table")
    if pts is not None:
        if not isinstance(pts, list):
            rep.error(fname, "points_table", "必须是数组")
        elif not pts:
            rep.error(fname, "points_table",
                      "空数组没有意义：要不就别写这个字段")
        else:
            for i, row in enumerate(pts):
                where = f"points_table[{i}]"
                if not isinstance(row, dict):
                    rep.error(fname, where, "每行必须是对象")
                    continue
                if "criterion" not in row:
                    rep.error(fname, f"{where}.criterion", "缺少 criterion")
                elif not isinstance(row["criterion"], str):
                    rep.error(fname, f"{where}.criterion", "必须是字符串")
                if "points" not in row:
                    rep.error(fname, f"{where}.points", "缺少 points")
                elif not isinstance(row["points"], (int, float)) \
                        or isinstance(row["points"], bool):
                    rep.error(fname, f"{where}.points", "必须是数字")
                elif row["points"] < 0:
                    rep.error(fname, f"{where}.points", "不得为负数")
                if "note" in row and not isinstance(row["note"], str):
                    rep.error(fname, f"{where}.note", "必须是字符串")


def _check_consistency(rep, fname, doc):
    """跨字段一致性检查"""
    elig = doc.get("eligibility", {})
    pt = elig.get("passport_types", {})
    prog = doc.get("program", {})
    pid = prog.get("id", "?")

    if not isinstance(pt, dict):
        return

    mainland = pt.get("mainland_china")

    # 一致性 1：标记为 not_eligible 的项目，应有 critical 风险说明
    if mainland == "not_eligible":
        risks = doc.get("risks", [])
        has_critical = any(
            isinstance(r, dict) and r.get("level") == "critical" for r in risks
        )
        if not has_critical:
            rep.warn(fname, "risks",
                     f"项目 {pid} 对大陆护照标记为 not_eligible，"
                     f"但缺少 critical 级别的风险说明（建议说明为何不可申请）")

    # 一致性 2：标记为 eligible 的项目应有配额机制说明
    # 四态化之后「没写 quota」已由必填校验拦死，这里只剩「待核实」需要提示。
    # 用 info 而不是 warn：--strict 下 warn 会让每周定时任务变红，而「待核实」
    # 是一项长期公开的待办，把它做成常红会让真正的「数据超期」失去信号。
    # 让它可见的机制放在两处：track.py 的 FRESHNESS.md 待核实清单，与 CI 的
    # 复核 issue —— 那两处是逐条列出来的，比一条红更可操作。
    if mainland == "eligible":
        tl = doc.get("timeline", {})
        if isinstance(tl, dict) and tl.get("quota_status") == "unverified":
            rep.note(fname, "timeline.quota_status",
                     f"项目 {pid} 对大陆护照开放，但配额仍为 unverified（待核实）")

    # 一致性 3：配额断言与项目标签不能互相打架。
    # no_quota_cap 是页面上的硬标签（筛选项），若配额状态说「有上限」，读者会看到
    # 两处相反的说法；反之标了 no_quota_cap 却判 capped 也同理。
    tl = doc.get("timeline", {})
    if isinstance(tl, dict):
        tags = (prog or {}).get("tags") or []
        status = tl.get("quota_status")
        if "no_quota_cap" in tags and status in ("capped", "not_published"):
            rep.error(fname, "program.tags",
                      f"标签 no_quota_cap 与 timeline.quota_status={status} 矛盾："
                      f"要么去掉标签，要么改配额状态")
        if status == "no_quota" and "no_quota_cap" not in tags:
            rep.warn(fname, "program.tags",
                     f"quota_status=no_quota 但缺少 no_quota_cap 标签，"
                     f"前端的「无名额上限」筛选会漏掉这条")


# ---------------------------------------------------------------------------
# 链接检查
# ---------------------------------------------------------------------------

def check_link(program_id, url, timeout=15, insecure_fallback=True):
    """检查单个 URL 是否可访问。

    返回 (program_id, url, status, detail)
    status 取值：
        "ok"        —— 可访问
        "warn"      —— 结果不确定（反爬、证书、超时），需人工确认
        "fail"      —— 明确失效（如 404、410）

    设计说明：
        官方签证/移民网站常有反爬机制（403/429）、或使用中间证书链导致
        部分网络环境下证书校验失败、或对特定地区限速。这些都不等于链接失效。
        因此本函数将"不确定"与"明确失效"分开处理，避免 CI 误报。
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            # Chrome/120 会被 iaeste.de 与 irishimmigration.ie 的 WAF 判为过期客户端
            # 直接 403；141 实测放行。版本号要跟着升，否则会凭空长出假告警。
            "Chrome/141.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
    }

    # 每次检查用独立 cookie jar：overseas.mofa.go.kr 的首页会先下发
    # TMOSHCooKie 再 307 回自身，不带 cookie 就是无限重定向（实测 23 跳后超时），
    # 带上 cookie 一次 200。这不是链接失效，是检查器没按浏览器的行为走。
    def _attempt(context):
        handlers = [urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())]
        if context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=context))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, method="GET", headers=headers)
        return opener.open(req, timeout=timeout)

    # 第一次：正常校验证书
    try:
        with _attempt(None) as resp:
            code = resp.getcode()
            if 200 <= code < 400:
                return (program_id, url, "ok", f"HTTP {code}")
            return (program_id, url, "warn", f"HTTP {code}")
    except urllib.error.HTTPError as e:
        if e.code in (403, 405, 429, 503):
            return (program_id, url, "warn",
                    f"HTTP {e.code}（反爬/限速，非失效）")
        if e.code in (404, 410):
            return (program_id, url, "fail", f"HTTP {e.code} 链接已失效")
        return (program_id, url, "warn", f"HTTP {e.code}")
    except urllib.error.URLError as e:
        reason = str(e.reason)
        if "CERTIFICATE_VERIFY_FAILED" in reason:
            # 证书链问题：尝试跳过校验重试
            if insecure_fallback:
                try:
                    ctx = ssl.create_default_context()
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                    with _attempt(ctx) as resp:
                        code = resp.getcode()
                        if 200 <= code < 400:
                            return (program_id, url, "warn",
                                    f"HTTP {code}（证书链不完整，链接本身可用）")
                        return (program_id, url, "warn", f"HTTP {code}")
                except Exception:  # noqa: BLE001
                    pass
            return (program_id, url, "warn",
                    "SSL 证书校验失败（可能为本地证书库缺失或网络限制）")
        if "timed out" in reason.lower() or "timeout" in reason.lower():
            return (program_id, url, "warn", "连接超时（可能为网络限制/目标站限速）")
        return (program_id, url, "warn", f"连接失败：{reason}")
    except Exception as e:  # noqa: BLE001
        return (program_id, url, "warn", f"异常：{type(e).__name__}: {e}")


def collect_urls(rep, doc, fname):
    """收集需要做存活检查的 URL，返回 (program_id, url, 字段路径)。

    第三个元素是字段路径，用于在报告里指明「哪一处的链接坏了」。没有它，
    同一个站点的链接在报告里只显示域名，改数据时还得自己回去数位置。

    ``steps[].official_link`` 曾被漏掉：11 个项目共 12 条步骤链接（各使领馆
    预约页、体检页、材料上传入口）从未进入过链接检查，等于长期无人复查。
    """
    urls = []
    prog = doc.get("program", {})
    pid = prog.get("id", os.path.splitext(fname)[0]) if isinstance(prog, dict) else os.path.splitext(fname)[0]
    if isinstance(prog, dict) and prog.get("official_url"):
        urls.append((pid, prog["official_url"], "program.official_url"))
    for i, s in enumerate(doc.get("sources") or []):
        if isinstance(s, dict) and s.get("url"):
            urls.append((pid, s["url"], f"sources[{i}].url"))
    for i, s in enumerate(doc.get("steps") or []):
        if isinstance(s, dict) and s.get("official_link"):
            urls.append((pid, s["official_link"], f"steps[{i}].official_link"))
    return urls


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------

def print_report(rep, as_json=False, strict=False):
    """输出报告。

    ``strict`` 必须与 ``main()`` 的退出码判定保持一致：--strict 下存在告警
    同样是失败。否则 CI 会打红，而日志正文却写着「结果: 通过」，互相矛盾。
    """
    failed = (not rep.ok) or (strict and bool(rep.warnings))

    if as_json:
        out = {
            "ok": rep.ok,
            "strict": strict,
            "failed": failed,
            "files_checked": rep.files_checked,
            "programs_checked": rep.programs_checked,
            "summary": {
                "errors": len(rep.errors),
                "warnings": len(rep.warnings),
                "info": len(rep.info),
            },
            "errors": [
                {"file": f, "field": fld, "message": m}
                for f, fld, m in rep.errors
            ],
            "warnings": [
                {"file": f, "field": fld, "message": m}
                for f, fld, m in rep.warnings
            ],
            "info": [
                {"file": f, "field": fld, "message": m}
                for f, fld, m in rep.info
            ],
            "links": [
                {"program": p, "field": fld, "url": u, "status": st, "detail": d}
                for p, u, st, d, fld in rep.link_results
            ],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    line = "=" * 72
    print(line)
    print("  overseas-program-dataset  数据校验报告")
    print(line)
    print()

    if rep.errors:
        print(f"[错误] {len(rep.errors)} 项 —— 必须修复")
        print("-" * 72)
        for f, fld, m in rep.errors:
            print(f"  {f}")
            print(f"    字段: {fld}")
            print(f"    问题: {m}")
        print()

    if rep.warnings:
        print(f"[警告] {len(rep.warnings)} 项 —— 建议修复")
        print("-" * 72)
        for f, fld, m in rep.warnings:
            print(f"  {f}  [{fld}]")
            print(f"    {m}")
        print()

    if rep.info:
        print(f"[提示] {len(rep.info)} 项")
        print("-" * 72)
        for f, fld, m in rep.info:
            print(f"  {f}  [{fld}]  {m}")
        print()

    if rep.link_results:
        oks = [r for r in rep.link_results if r[2] == "ok"]
        warns = [r for r in rep.link_results if r[2] == "warn"]
        fails = [r for r in rep.link_results if r[2] == "fail"]
        print(f"[链接检查] 共 {len(rep.link_results)} 条 —— "
              f"正常 {len(oks)} / 待确认 {len(warns)} / 失效 {len(fails)}")
        print("-" * 72)
        for p, u, st, d, fld in rep.link_results:
            mark = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}[st]
            print(f"  [{mark}] {p}  [{fld}]")
            print(f"         {u}")
            print(f"         {d}")
        print()
        if warns:
            print("  说明：标记为 WARN 的链接多为反爬、证书链或网络限制所致，")
            print("        不等于链接失效。建议在能正常访问该站点的网络环境下人工确认。")
            print()
        if fails:
            rep.error("links", "-", f"{len(fails)} 条官方链接已明确失效，请更新")
        print()

    print(line)
    status = "失败" if failed else "通过"
    print(f"  结果: {status}")
    print(f"  检查文件: {rep.files_checked} 个")
    print(f"  检查项目: {rep.programs_checked} 个")
    print(f"  错误 {len(rep.errors)} / 警告 {len(rep.warnings)}")
    if strict and rep.warnings and rep.ok:
        print("  说明: --strict 已启用，上述告警同样计为失败")
    print(line)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="校验 overseas-program-dataset 的数据文件"
    )
    parser.add_argument("--check-links", action="store_true",
                        help="检查所有官方链接是否存活（需要网络）")
    parser.add_argument("--json", action="store_true",
                        help="以 JSON 格式输出报告")
    parser.add_argument("--strict", action="store_true",
                        help="警告也视为失败（退出码 1）")
    parser.add_argument("--timeout", type=int, default=15,
                        help="链接检查超时秒数（默认 15）")
    args = parser.parse_args()

    rep = Report()

    # 检查目录存在
    if not os.path.isdir(PROGRAMS_DIR):
        rep.error("data/programs/", "-", f"目录不存在：{PROGRAMS_DIR}")
        print_report(rep, args.json, args.strict)
        sys.exit(1)

    # 检查 schema 本身可解析
    if os.path.isfile(SCHEMA_PATH):
        try:
            with open(SCHEMA_PATH, "r", encoding="utf-8") as fh:
                json.load(fh)
            rep.files_checked += 1
        except json.JSONDecodeError as e:
            rep.error("data/schema.json", "-", f"JSON 解析失败：{e}")
    else:
        rep.warn("data/schema.json", "-", "schema 文件不存在")

    # 遍历项目文件
    files = sorted(
        f for f in os.listdir(PROGRAMS_DIR) if f.endswith(".json")
    )
    if not files:
        rep.error("data/programs/", "-", "目录下没有找到任何 .json 文件")

    id_seen = {}
    all_urls = []

    for fname in files:
        path = os.path.join(PROGRAMS_DIR, fname)
        rep.files_checked += 1

        try:
            with open(path, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except json.JSONDecodeError as e:
            rep.error(fname, "-", f"JSON 解析失败：{e.msg}（行 {e.lineno} 列 {e.colno}）")
            continue
        except UnicodeDecodeError:
            rep.error(fname, "-", "文件编码错误，必须为 UTF-8")
            continue

        if not isinstance(doc, dict):
            rep.error(fname, "-", "顶层必须是 JSON 对象")
            continue

        rep.programs_checked += 1
        validate_program(rep, fname, doc)

        # 检查 id 唯一性
        pid = doc.get("program", {}).get("id") if isinstance(doc.get("program"), dict) else None
        if pid:
            if pid in id_seen:
                rep.error(fname, "program.id",
                          f"项目 id '{pid}' 与 {id_seen[pid]} 重复")
            else:
                id_seen[pid] = fname

            # 检查文件名与 id 是否一致（建议而非强制）
            expected = f"{pid}.json"
            if fname != expected:
                rep.warn(fname, "-",
                         f"文件名与 program.id 不一致，建议改为 '{expected}'")

        if args.check_links:
            all_urls.extend(collect_urls(rep, doc, fname))

    # 并行检查链接
    if args.check_links and all_urls:
        # 去重（同一 URL 可能出现在多个项目中），保留首次出现的字段路径
        seen = set()
        unique = []
        for pid, url, field in all_urls:
            if url not in seen:
                seen.add(url)
                unique.append((pid, url, field))

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {
                pool.submit(check_link, pid, url, args.timeout): (pid, url, field)
                for pid, url, field in unique
            }
            for fut in as_completed(futures):
                pid, url, field = futures[fut]
                try:
                    _pid, _url, status, detail = fut.result()
                except Exception as e:  # noqa: BLE001
                    status, detail = "fail", f"检查器异常：{e}"
                rep.link_results.append((pid, url, status, detail, field))

        rep.link_results.sort(key=lambda r: (r[0], r[4]))

    print_report(rep, args.json, args.strict)

    if not rep.ok:
        sys.exit(1)
    if args.strict and rep.warnings:
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
