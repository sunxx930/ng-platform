#!/usr/bin/env python3
"""法规素材 → 条文级知识库（打破文件界限，按分类合并输出）。

素材有两种形态，脚本都要吃下：
  ① EY 税法数据库导出件：Part A(结构化元数据) + Part B(正文) + Part C(录入信息)
  ② 原生公文 PDF：直接就是正文，元数据只能从文件名/正文推

产物三层（同一条文在多层出现，且永远自带【文号 条号】）：
  按税种规则/<税种>/<处理规则>.md   —— 税种 × 该税种下的具体处理规则
  按事件/<主体>.md                  —— 同一事件的**跨税种条文组合**
  _索引.md                          —— 总览与待归类

用法:
  python3 scripts/reg_build.py --src "/Volumes/LaCie/法规汇编/0 特定单位相关法规" \
      --out ~/ng-regs
"""
from __future__ import annotations

import argparse
import collections
import datetime
import difflib
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import pymupdf

# ---------- 税种 / 处理规则 ----------
TAXES = ["增值税", "营业税", "印花税", "契税", "土地增值税", "城镇土地使用税", "房产税",
         "企业所得税", "个人所得税", "消费税", "资源税", "车船税", "城市维护建设税",
         "耕地占用税", "烟叶税", "船舶吨税", "关税", "教育费附加"]

# 旧称/别称 → 标准税种名（老文件里常写旧名，不映射会整份漏掉）
TAX_ALIAS = {
    "土地使用税": "城镇土地使用税",
    "车船使用税": "车船税",
    "车船使用牌照税": "车船税",
    "城市房地产税": "房产税",
    "工商统一税": "增值税",
    "产品税": "增值税",
    "进口环节增值税": "增值税",
    "进口税收": "关税",
}

# 处理规则 → 命中关键词。**一条条文允许多个归类**（用户 2026-09-28）：
# 例如「不征收过户环节的证券交易印花税」既属产权转移、也属免征项目。
# 顺序只用于展示排序，不再"先命中先用"。
RULES = [
    # —— 结构性条款（不是边角料：它们界定适用范围、解释概念、规定程序）——
    ("适用对象", ["各省、自治区、直辖市", "各计划单列市", "现将有关", "通知如下",
                  "批复如下", "公告如下", "收悉"]),
    ("定义", ["是指", "所称", "本办法所称", "本公告所称", "本通知所称", "系指"]),
    ("程序", ["报送", "备案", "申报", "出具", "确认表", "管理办法", "监督管理",
              "缴纳期限", "纳税期限", "划转入库", "征收管理"]),
    # —— 实体规则 ——
    ("源泉扣缴", ["代扣代缴", "源泉扣缴", "扣缴义务人"]),
    ("免征项目", ["免征", "免税", "免征项目", "免缴", "不征收", "不予征收"]),
    ("产权转移", ["产权转移", "股权转让", "过户", "书据"]),
    ("资金账簿", ["资金账簿", "账簿"]),
    ("购销合同", ["购销合同"]),
    # 「建筑安装」单独出现时多指企业类型（建筑安装企业），不是合同类型 —— 必须带"合同"才认
    ("工程合同", ["工程合同", "建筑安装合同", "建设工程合同", "安装工程合同"]),
    ("货运合同", ["货运合同", "运输合同"]),
    ("借款合同", ["借款合同"]),
    ("保险合同", ["保险合同"]),
    ("租赁合同", ["租赁合同", "经营租赁", "融资租赁"]),
    ("收入", ["收入", "所得额", "应税所得"]),
    ("成本费用的扣除", ["成本", "费用", "扣除"]),
    ("税收优惠", ["优惠", "减半", "减征", "先征后退", "即征即退", "退税"]),
]

# 主体：单位 / 辖区。特征强，**文件名、标题、正文都可认**
# （发文机关常只在正文里出现，如文件名只有「关于…的通告」而正文写着「国家税务总局深圳市税务局」）
SUBJECTS = [
    ("金融资产管理公司", ["资产公司", "资产管理公司", "信达", "华融", "长城资产", "东方资产"]),
    ("军队军工", ["军队", "军品", "军工", "军事", "保障性企业"]),
    ("核工业", ["核工业", "核电"]),
    ("社会保障基金", ["社会保障基金", "养老保险基金"]),
    ("证券投资者保护基金", ["证券投资者保护基金"]),
    ("保险保障基金", ["保险保障基金"]),
    ("消防救援队伍", ["消防救援"]),
    ("铁路", ["铁路", "铁道", "青藏铁路"]),
    ("邮政储蓄与三农", ["邮政储蓄", "三农", "涉农贷款"]),
    ("商品储备", ["商品储备", "粮棉", "粮油", "物资储备"]),
    ("银行业不良债权", ["以物抵债", "不良债权"]),
    ("农村信用社", ["农村信用社"]),
    ("西气东输", ["西气东输"]),
    ("兵器工业", ["兵器工业", "兵器装备"]),
    # 「公安」「司法」单独用会误伤（正文常出现「人民法院」等）——必须带"部门"
    ("公安司法", ["公安部门", "司法部门", "公安、司法", "公安部和司法部"]),
]

# 事项主体（强特征）：**可以认条文正文** —— 一条讲股权代持的条文，这份文件就是在讲它。
# 与「单位/辖区」的区别：单位类绝不能用正文判（实测：深圳一份房产税 Q&A 里有一条讲
# 「军队车船…免征车船使用税」，正文认「军队」就把整份错认成军队军工文件）。
TOPIC_SUBJECTS = [
    ("股权代持", ["股权代持", "代持关系", "显名股东", "隐名股东"]),
    ("股权变更登记", ["股权变更登记", "股东变更登记"]),
]

# 辖区主体：**只认文件名/标题，且优先用文件所在目录**。
# ⚠ 绝不能让辖区从正文认：全国性文件的发文对象里就列着「各省…北京市税务局…深圳市税务局…」，
#   一认正文就误判（实测：全国通用文件凭空冒出「北京市」事件 48 条；批次0 的铁路文件
#   也因为收文单位列表被认成北京市）。辖区可靠信号是**用户的目录划分**。
# ⚠ **顺序有意义**：命中即返回，所以要按「从特殊到一般」排。
# 特殊经济区域必须排在城市之前 —— 实测「河套深港科技创新合作区**深圳园区**…」
# 同时含「河套」和「深圳」，若深圳在前就会把河套的文件错标成深圳市。
LOCALITY_DIRS = {
    # 特殊经济区域（「3 前海、横琴、平潭、南沙、河套相关法规」）：各自独立成辖区
    "河套": "河套", "横琴": "横琴", "前海": "前海", "平潭": "平潭", "南沙": "南沙",
    # 城市 / 省。⚠ **城市一律排在「广东」之前** —— 发文机关常写「广东省惠州市财政局」，
    # 广东在前就会命中广东、把惠州市错标成广东省（2026-09-30 实测）。
    "深圳": "深圳市", "上海": "上海市", "北京": "北京市", "厦门": "厦门市",
    "苏州": "苏州市", "珠海": "珠海市",
    # 大湾区地市（2026-09-30 加）：这些文件标题/文件名多含_市名_，但词表里没有就落成
    # "印发《…办法》"这类话题名。⚠ 只加**全称**——单字简称会误伤（「粤港澳」含「粤」，
    # 加裸「粤」会把所有大湾区文件错标成广东省）。
    "广州": "广州市", "东莞": "东莞市", "佛山": "佛山市", "惠州": "惠州市",
    "江门": "江门市", "肇庆": "肇庆市", "中山": "中山市",
    # 省：放最后（上面城市更具体）
    "广东": "广东省",
}


def ey_issuer(head: str) -> str:
    """从 EY Part A 里取**发文机关**（Issuing Body*）字段——多行值拼起来。

    ⚠ 只认发文机关，**绝不认收文单位**：收文单位会列别的地区（LOCALITY_DIRS 的说明）。
    发文机关是"这份文件是谁发的"，其名里的地区即该文件的辖区。
    """
    lines = [l.strip() for l in head.splitlines()]
    labels = {"status", "title*", "access", "restriction", "issuing body*", "circular",
              "coding", "year*", "circular number", "effectiveness *", "location*", "related",
              "industry*", "language*", "effective", "date*", "date of", "suspension",
              "announcement", "type of rule *", "tax rules", "type of tax", "sub-type of tax",
              "topic", "daily update", "weekly express", "in-depth", "analysis", "others"}
    for i, l in enumerate(lines):
        if l.lower().startswith("issuing body"):
            out = []
            for x in lines[i + 1:]:
                if not x:
                    continue
                if x.lower() in labels or x.lower().rstrip(":：") in labels:
                    break
                out.append(x)
            return " ".join(out)
    return ""


def issuer_from_tail(body: str) -> str:
    """非 EY 件：从**正文落款**取发文机关（日期行前 1-3 行里像机关名的）。

    只作辖区判定的**兜底**信号，命中要含地区全称才有用；范围限定在末尾日期附近，
    避开正文里提到的机关。
    """
    lines = [l.strip() for l in body.splitlines() if l.strip()]
    for i in range(len(lines) - 1, -1, -1):
        if re.fullmatch(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", lines[i]):
            cand = [l for l in lines[max(0, i - 3):i]
                    if re.search(r"(局|委|厅|部|政府|税务局|财政)", l)]
            return " ".join(cand)
    return ""


def locality_hint(p: Path, title: str = "", issuer: str = "") -> str:
    """判辖区。**文件名/标题优先，再次发文机关，目录最后**（目录取最深的那个）。

    为什么文件名优先：省市目录是混排的 —— 实测「…/深圳地方法规/房产税…/1 广东省城镇土地
    使用税实施细则.pdf」放在深圳目录下，但它是**广东省**的文件；只看目录会错标成深圳市。
    目录取最深：越靠近文件的目录越具体。
    发文机关（issuer）排在目录之前：有些文件标题里没有市名（如「关于落实粤港澳大湾区
    个人所得税优惠政策的通知」），但发文机关写着「深圳市人力资源和社会保障局」。
    只有 issuer 里含**地区全称**时才命中，全国性文件（财政部/税务总局）不会误判。
    """
    for text in (title, p.name, issuer):
        for k, v in LOCALITY_DIRS.items():
            if k in text:
                return v
    for part in reversed(p.parts):          # 从最深的目录往上找
        for k, v in LOCALITY_DIRS.items():
            if k in part:
                return v
    return ""


# 事项维度（弱特征）：**只认标题**。
# 「地方教育附加」这类词通用优惠公告正文里常顺带提到（如六税一费公告），
# 拿正文判会把文件错认成"关于地方教育附加"（实测冒出过假事件）。
# 但标题写了《…地方教育附加征收管理办法》的，就确实是讲它 —— 所以只匹配标题。
TITLE_TOPICS = [
    ("地方教育附加", ["地方教育附加"]),
    ("教育费附加", ["教育费附加"]),
    ("增值税起征点", ["增值税起征点", "起征点"]),
]


def title_topic(title: str) -> str:
    """从标题里取出「事项」——仅在**主体识别不出**时用来给通用政策文件当事件名。

    如「关于延续实施养老、托育、家政等社区家庭服务业税费优惠政策的公告」
    → 「养老、托育、家政等社区家庭服务业税费优惠」。
    """
    t = re.sub(r"^关于(继续|延续)?(实施|执行)?", "", title or "")
    t = re.sub(r"(有关)?(税收|税费)?(政策)?(问题)?的(公告|通知|批复|函|规定|办法|通告)$", "", t)
    t = re.sub(r"[，,。；;]$", "", t).strip()
    # 上限：**只为挡"整段正文被当成标题"的垃圾**，不能当正常标题的长度闸门。
    # ⚠ 2026-10-09 修：原为 40 —— 而 `title` 常是「文号 + 名称」没剥开的长串
    # （`doc_no_from_name` 认不出发文机关连写的文号时就整串返回），一过 40 字就取不出事项；
    # 这类文档又没有主体 → 事件为空 → 条文既没税种落点也没事件，**整份不进合并层**
    # （实测：发改委 商务部令第48号 自贸区负面清单 46 字丢 28 条、工商外企字[2007]282号 101 字丢 6 条；
    #   对照 47号 39 字就正常）。全库文件名的最大长度 101 字，故放到 120 覆盖全部。
    return t if 3 <= len(t) <= 120 else ""

def short_title(title: str) -> str:
    """短标题：给文号消歧用（仅当同一文号被多份文件共用时）。

    如「关于个人所得税征收管理若干问题的公告（2018年修正）」→「个人所得税征收管理」。
    """
    t = re.sub(r"[（(][^）)]*(修正|修订|废止|修改)[^）)]*[）)]", "", title or "")
    t = re.sub(r"^关于(继续|延续)?(实施|执行)?", "", t)
    t = re.sub(r"^(印发|发布|公布|修订印发)", "", t)      # 「关于发布《…》的公告」→ 去掉"发布"
    # 「若干」要跟「问题」一起剥，否则「…管理若干问题的公告」会剩下个「…管理若干」
    # （用户 2026-09-29：「若干。。。。不能省略」，指的就是这种残缺）
    t = re.sub(r"(若干)?(有关)?(税收|税费)?(政策)?(问题)?的(公告|通知|批复|函|规定|办法|通告|实施细则)$", "", t)
    t = t.strip("《》 　")
    if t.startswith("《"):                                # 标题整体被书名号包住
        t = t[1:].split("》")[0] or t
    # **不截断**（用户 2026-09-29：「若干。。。。不能省略」）——
    # 截断会把「个人所得税征收管理若干问题的公告」砍成「个人所得税征收管理若干」，
    # 意思都不完整了。宁可长，不可残。
    return t or (title or "")


def _topic_covered(topic: str, subs: list[str]) -> bool:
    """标题事项是否已被某个主体覆盖（含包含关系，忽略标点）。"""
    def key(x: str) -> str:
        return re.sub(r"[^\w]", "", x or "")
    t = key(topic)
    if not t:
        return True
    return any(s and (key(s) in t or t in key(s)) for s in subs)


_CLAUSE = re.compile(r"^([一二三四五六七八九十百]+、|\d+[．.]|[（(][一二三四五六七八九十]+[)）]|第[一二三四五六七八九十百零\d]+条)")
_SENT_END = re.compile(r"[。；：！？:；]$")
_PAGENO = re.compile(r"^\d+$")
_JUNK = ("Tax Law", "TaxLaw", "Information in this database", "Due to time constraint",
         "Part A", "Part B", "Part C", "Proprietary and confidential",
         "Attachment", "Attachment List")

_LABELS: list[str] = []      # EY 的 Part A 元数据已弃用（不是权威口径，且多数文件没有）
_LBL: set[str] = set()


def norm(s: str) -> str:
    """去标点空白，用于作废比对（批注覆盖文字与正文的标点常不一致）。"""
    return re.sub(r"[\s．.、，,。；;：:（）()【】\[\]《》]", "", s)


# 康熙部首 / CJK 部首码位 → 正体汉字（NFKC **归不掉**这些，必须显式映射）
# 来源：PDF 从税务网站复制时把汉字替换成了同形部首码位，如 ⼈(U+2F08) 代替 人。
# 不修的话「纳税人」搜不到正文里的「纳税⼈」。
_RADICALS = {
    "⺠": "民", "⻛": "风", "⻚": "页", "⻔": "门", "⻄": "西", "⻅": "见", "⻓": "长",
    "⻝": "食", "⻢": "马", "⻉": "贝", "⻋": "车", "⻘": "青", "⻜": "飞", "⻩": "黄",
    "⻰": "龙", "⻳": "龟", "⺟": "母", "⺘": "手", "⺙": "攴", "⺮": "竹", "⺯": "糸",
    "⺰": "糸", "⺱": "网", "⺲": "网", "⺳": "网", "⺴": "网", "⺵": "网", "⺶": "羊",
    "⺷": "羊", "⺸": "羊", "⺹": "老", "⺺": "而", "⺻": "耒", "⺼": "肉", "⺽": "肉",
    "⺾": "艸", "⺿": "艸", "⻀": "艸", "⻁": "虎", "⻂": "衣", "⻃": "西", "⻆": "角",
    "⻈": "言", "⻊": "足", "⻌": "辵", "⻍": "辵", "⻎": "辵", "⻏": "邑", "⻐": "酉",
    "⻑": "長", "⻒": "長", "⻕": "阜", "⻖": "阜", "⻗": "雨", "⻙": "韋", "⻞": "食",
    "⻟": "食", "⻠": "食", "⻣": "骨", "⻤": "鬼", "⻥": "魚", "⻦": "鳥", "⻧": "鹵",
    "⻨": "麥", "⻪": "黽", "⻫": "齊", "⻬": "齊", "⻭": "齒", "⻮": "齒", "⻯": "龍",
    "⻱": "龜", "⻲": "龜", "⽔": "水", "⽕": "火", "⽊": "木", "⽟": "玉", "⽣": "生",
    "⽬": "目", "⽭": "矛", "⽮": "矢", "⽯": "石", "⽰": "示", "⽲": "禾", "⽳": "穴",
    "⽴": "立", "⽵": "竹", "⽶": "米", "⽷": "糸", "⽸": "缶", "⽹": "网", "⽺": "羊",
    "⽻": "羽", "⽼": "老", "⽽": "而", "⽿": "耳", "⾁": "肉", "⾂": "臣", "⾃": "自",
    "⾄": "至", "⾅": "臼", "⾆": "舌", "⾇": "舛", "⾈": "舟", "⾉": "艮", "⾊": "色",
    "⾋": "艸", "⾌": "虍", "⾍": "虫", "⾎": "血", "⾏": "行", "⾐": "衣", "⾒": "見",
    "⾓": "角", "⾔": "言", "⾕": "谷", "⾖": "豆", "⾗": "豕", "⾘": "豸", "⾙": "貝",
    "⾚": "赤", "⾛": "走", "⾜": "足", "⾝": "身", "⾞": "車", "⾟": "辛", "⾠": "辰",
    "⾡": "辵", "⾢": "邑", "⾣": "酉", "⾤": "釆", "⾥": "里", "⾦": "金", "⾧": "長",
    "⾨": "門", "⾩": "阜", "⾪": "隶", "⾫": "隹", "⾬": "雨", "⾭": "青", "⾮": "非",
    "⾯": "面", "⾰": "革", "⾱": "韋", "⾲": "韭", "⾳": "音", "⾴": "頁", "⾵": "風",
    "⾶": "飛", "⾷": "食", "⾸": "首", "⾹": "香", "⾺": "馬", "⾻": "骨", "⾼": "高",
    "⾽": "髟", "⾾": "鬥", "⾿": "鬯", "⿀": "鬲", "⿁": "鬼", "⿂": "魚", "⿃": "鳥",
    "⿄": "鹵", "⿅": "鹿", "⿆": "麥", "⿇": "麻", "⿈": "黃", "⿉": "黍", "⿊": "黑",
    "⿋": "黹", "⿌": "黽", "⿍": "鼎", "⿎": "鼓", "⿏": "鼠", "⿐": "鼻", "⿑": "齊",
    "⿒": "齒", "⿓": "龍", "⿔": "龜", "⿕": "龠",
    "⼀": "一", "⼁": "丨", "⼂": "丶", "⼃": "丿", "⼄": "乙", "⼅": "亅", "⼆": "二",
    "⼇": "亠", "⼈": "人", "⼉": "儿", "⼊": "入", "⼋": "八", "⼌": "冂", "⼍": "冖",
    "⼎": "冫", "⼏": "几", "⼐": "凵", "⼑": "刀", "⼒": "力", "⼓": "勹", "⼔": "匕",
    "⼕": "匚", "⼖": "匸", "⼗": "十", "⼘": "卜", "⼙": "卩", "⼚": "厂", "⼛": "厶",
    "⼜": "又", "⼝": "口", "⼞": "囗", "⼟": "土", "⼠": "士", "⼡": "夂", "⼢": "夊",
    "⼣": "夕", "⼤": "大", "⼥": "女", "⼦": "子", "⼧": "宀", "⼨": "寸", "⼩": "小",
    "⼪": "尢", "⼫": "尸", "⼬": "屮", "⼭": "山", "⼮": "巛", "⼯": "工", "⼰": "己",
    "⼱": "巾", "⼲": "干", "⼳": "幺", "⼴": "广", "⼵": "廴", "⼶": "廾", "⼷": "弋",
    "⼸": "弓", "⼹": "彐", "⼺": "彡", "⼻": "彳", "⼼": "心", "⼽": "戈", "⼾": "戶",
    "⼿": "手", "⽀": "支", "⽁": "攴", "⽂": "文", "⽃": "斗", "⽄": "斤", "⽅": "方",
    "⽆": "无", "⽇": "日", "⽈": "曰", "⽉": "月", "⽊": "木", "⽋": "欠", "⽌": "止",
    "⽍": "歹", "⽎": "殳", "⽏": "毋", "⽐": "比", "⽑": "毛", "⽒": "氏", "⽓": "气",
}


# 「法律数据库导出件」形态（第三种）：开头是「标签：\n值」的元数据块
_META_LABELS = ("发文机关", "发布日期", "生效日期", "失效日期", "时效性", "文号",
                "相关法规", "法规文号", "效力状态")


def split_meta_head(raw: str) -> tuple[dict, str]:
    """剥离法律数据库导出件的元数据头，返回 (元数据, 正文)。

    形态：`<标题>\\n发文机关：\\n值\\n发布日期：\\n值…`，随后正文里**标题与文号又各出现一次**。
    元数据是公开发布信息（机关/日期/时效性），保留作文件级事实；
    但**不参与分类**——分类一律从条文正文自析。
    """
    lines = [l.strip() for l in raw.splitlines() if l.strip()]
    start = None
    for i, s in enumerate(lines[:12]):
        if s.rstrip("：:").strip() in _META_LABELS:
            start = i
            break
    if start is None:
        return {}, raw
    meta, i = {}, start
    while i < len(lines):
        key = lines[i].rstrip("：:").strip()
        if key in _META_LABELS and i + 1 < len(lines):
            meta[key] = lines[i + 1]
            i += 2
        else:
            break
    return meta, "\n".join(lines[i:])


# 「条文起头」判据：用来判断一段文本里**是否已经含条文** ——
# `canonic` 的 `_FOOT` 与 `strip_web_prefix` 都拿它当"别把正文切掉"的闸门（用户 2026-10-10）。
_FOOT_BODY = re.compile(r"(?m)^\s*第[一二三四五六七八九十百零\d]+条")


def canonic(text: str) -> str:
    """NFKC 归一化 + 清洗网页复制噪声。

    原生公文多是从税务网站复制来的，会带：
      - 兼容/异体字符（⾼⽂⽇ 之类，NFKC 可还原成正体）
      - 站点头：搜索 / 高级搜索 / 成文日期 / 字体：… / 分享到 / 【打印】【下载】
    """
    import unicodedata
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(str.maketrans(_RADICALS))          # ← 部首码位还原成正体汉字
    # 站点导航图标字体（私用区码位  之类）夹在栏目名之间：换成空格再交给按行丢弃，
    # 否则「国家税务总局各省级税务局」整行匹配不上 _NAV_LINE，会粘进最后一条条文
    # （实测 63 号令第一百三十九条尾带「…同时废止。国家税务总局各省级税务局直属单位税务相关」）。
    text = re.sub(r"[-]", " ", text)
    # 扫描件 OCR 带出的**页码碎片**（「—2—」「个- 1-人」这种版面页码被 OCR 当正文）；
    # 夹在汉字中间的更常见，按行丢弃治不了，只能就地抹掉。真条文里几乎不出现「—数字—」。
    text = re.sub(r"[—–－]\s*\d{1,4}\s*[—–－]", "", text)
    text = re.sub(r"(?<=[一-鿿])\s*[-–－]\s*\d{1,3}\s*[-–－]\s*(?=[一-鿿])", "", text)
    # 税务网站页脚：从「纠错或建议」起是一整块站点模板（含"热门关键词:个人所得税增值税
    # 企业所得税…"这种热词串）。**不清掉会污染税种分类** —— 实测《财税[2026]39号》
    # （平潭增值税消费税退税）因此被误归了「企业所得税」。整库有 8 份带此页脚。
    # ⚠ 只认**开头 5% 之外**的命中。同一个站点模板里，「本站热词」既可能是页眉
    # （实测《公告2023年第35号》在位置 7，切了整篇只剩 1 条），也可能是页脚模板
    # （实测《财税[2026]39号》在 17% 处 —— 它后面还跟着附件大表格，所以页脚不在"末尾"，
    #   按"后半段"判会漏掉）。用 "不在开头" 这个特征一次覆盖两种情况。
    _FOOT = re.compile(r"(?m)^\s*(?:纠错或建议|热门关键词|本站热词|网站标识码|当前位置\s*[:：]|京ICP备)")
    # ⚠ 2026-10-10 修：**命中即截尾太狠**。gov.cn 打印件会把**站点页脚模板排在正文之前**
    #   （不是页脚在末尾的常态）—— 实测《国令第784号》「网站标识码」落在 9% 处，截尾把
    #   国务院令 + 第一条…第十三条连元数据一起砍光，整篇只剩 106 字导航；全库清单 2522 份里
    #   共 4 份中招（财综[2023]10号 25% / 国令784号 9% / 财税[2026]50号 12% / 财关税[2024]19号 37%）。
    #   改为：**只有锚点之后确实没有条文**（即真页脚在末尾，原意覆盖的 8 份热词页脚件都是这种）
    #   才截尾；锚点后还有条文的，交给下面的**按行丢弃** —— `_FOOT_ANCHOR`/`_NAV_LINE` 本来就能
    #   删掉这些站点模板行（含「热门关键词:个人所得税增值税企业所得税…」那串热词，NFKC 后照样命中）。
    for _m in _FOOT.finditer(text):
        if _m.start() > len(text) * 0.05:
            if not _FOOT_BODY.search(text[_m.start():]):
                text = text[: _m.start()]
            break
    drop = re.compile(r"^(搜索|高级搜索|成文日期|字体|分享到|【?打印】?$|【?下载】?$|"
                      r"发布日期|发布时间|索引号|来源|字号|正文下载|相关文章|扫一扫|"
                      r"page\s*\d+\s*of\s*\d+|第\s*\d+\s*页\s*共\s*\d+\s*页)")

    # 网站页脚 / 导航整块：页脚行在 PDF 文本层里是**独立行**，会被后续的版面合并
    # （clean_body）粘进正文尾行，污染条文与检索（实测前海《财税[2026]3号》正文尾
    # 粘出「…2026年1月19日 i深圳粤省事… 备案序号:粤ICP备… 无障碍浏览|关怀版|…」）。
    # ⚠ 不能沿用上面 _FOOT 的"命中后截到尾"——有的文件页脚出现在 17% 处、后面还跟着
    #   附件大表格（实测《财税[2026]39号》），硬截会把附件整块丢掉。改用**按行丢弃**：
    #   只删页脚行本身，其后内容原样保留。
    # 判据要**高精度**：用「备案」二字会误伤正文（「备案管理」「备案登记」比比皆是），
    #   只有站点模板专有的锚点词才算；纯导航词则要求**整行**只由导航词与分隔符组成。
    # ⚠ 只有**站点模板专有**的词才允许子串匹配；像「数据开放」「无障碍」「邮编」
    #   这些词在正文里也常见（《人工智能产业促进条例》「建设公共数据开放平台」、
    #   《互联网租赁自行车…规定》「消防通道、无障碍设施」、办税厅地址「邮编:518023」），
    #   子串匹配会整行误删 —— 实测因此让深圳批次少 5 条。歧义词一律要求**行首**。
    _FOOT_ANCHOR = re.compile(
        r"ICP备|网站标识码|公网安备|网站地图|网站管理|访问统计|隐私声明|友情链接|"
        r"无障碍浏览|版权所有|纠错或建议|热门关键词|本站热词|"
        r"请输入关键词|请输入关键字|请输入您要搜索|请输入您要查询|智能问答|关怀版|"
        r"热门搜索|"
        # 各站点专有模板词（横琴合作区 / 广东省府 / 国家税务总局 门户）
        r"Guangdong-Macao|合作区概览|横琴新视界|澳门办事处网站|"
        r"一图读懂|答记者问|全部文件解读|搜一搜|收藏订阅|中国政府网|"
        r"语言切换|无障碍模式|网站支持IPV6|微信扫一扫|当前位置|羊坊店西路|"
        r"DEPARTMENTOF|移动门户|您所在的位置|Q搜索|"
        r"^\s*(?:联系我们|主办单位|主办\s*[:：]|承办单位|承办\s*[:：]|"
        r"技术支持\s*[:：]|办公地址|邮政编码|相关附件\s*[:：]|首页\s*[>＞])")
    _NAV_WORD = ("首页|政务公开|政务服务|互动交流|信息公开|政府信息公开|新闻发布|"
                 "纳税服务|总局概况|政策法规|政策解读|专题专栏|专题聚焦|动态新闻|"
                 "通知公告|在线办事|常见问题|征集调查|咨询诉求|留言选登|采购招标|"
                 "民生事务|统计数据|规划建设|法律服务|法律事务|金融服务|招商指引|"
                 "信息公开指南|信息公开制度文件|信息公开目录|信息公开年度报告|"
                 "信息依申请公开|广东政务服务网|全省政务服务一网通办|"
                 "了解前海|投资前海|魅力横琴|合作区概览|合作区简介|机构领导|组织架构|"
                 "横琴新视界|社交媒体目录|横琴总体方案全文|澳门办事处网站|一键Link|"
                 "无障碍模式|无障碍浏览|语言切换|网站支持IPV6|微信扫一扫|"
                 "i深圳|粤省事|粤商通|深i企|前海清风|搜索|高级搜索|"
                 "关怀版|数据开放|智能问答|简体|繁体|En|"
                 # 国家税务总局门户页脚的栏目行（「国家税务总局各省级税务局 直属单位 税务相关」）
                 "国家税务总局各省级税务局|直属单位|税务相关")
    _NAV_LINE = re.compile(r"^[\s|/\-—·>＞<>]*(?:(?:%s)[\s|/\-—·>＞<>]*)+$" % _NAV_WORD)

    def keep(l: str) -> bool:
        s = l.strip()
        # ⚠ 以冒号结尾的是**元数据标签行**（发文机关：/发布日期：/文号：…），
        # 不是网页噪声。NFKC 会把全角「：」变半角「:」。此前误删了标签行，
        # 导致整个元数据块解析中断、标签值被当条文。
        if s.endswith((":", "：")):
            return True
        if _FOOT_ANCHOR.search(s) or _NAV_LINE.match(s):
            return False
        return not drop.match(s)

    # 国家税务总局门户的「历史沿革 / 关联解读 / 关联文件」侧栏：整块排在页末，
    # 纯文本里与正文连成一片，会被粘进**最后一条条文**（实测 63 号令第六十三条-(二)
    # 尾部带了 700 余字的侧栏：全部历史版本 + 时效性 + 关联法条 + 搜索框文字）。
    # 判据=某行恰为「历史沿革」且随后 5 行内出现「时效性」；块尾在「收藏/订阅」行。
    # 硬性止损：遇到下一条「第X条」立刻停，绝不越过正文。
    _lines = text.splitlines()
    _kill = [False] * len(_lines)
    for _i, _l in enumerate(_lines):
        if _l.strip() != "历史沿革" or not any(
                _x.strip().startswith("时效性") for _x in _lines[_i + 1: _i + 6]):
            continue
        _j = _i
        while _j < len(_lines):
            _kill[_j] = True
            _t = _lines[_j].strip()
            if _j > _i and (_t.startswith("收藏") or _t == "订阅"):
                # 「收藏」与「订阅」常被排成两行，后面那行一并吃掉
                while _j + 1 < len(_lines) and _lines[_j + 1].strip() in ("订阅", "收藏订阅"):
                    _j += 1
                    _kill[_j] = True
                break
            if re.match(r"^第[一二三四五六七八九十百零\d]+条", _t):
                break
            _j += 1
    return "\n".join(l for _i, l in enumerate(_lines) if not _kill[_i] and keep(l))


def strip_web_prefix(body: str) -> str:
    """站点头常与首行正文粘成一行（…网站纠错财政部 税务总局关于…）→ 从标题处截断。

    ⚠ 只能在**正文**上做：带 re.S 的正则若跑在全文上，会把 EY 文档的 Part A 元数据一起吃掉。
    ⚠ 2026-10-10 修：**要切掉的那段里若含条文，就不切**。该正则用 `^.*?` 在**全文**里找第一处
      「财政部/国家税务总局/国务院/海关总署 + 关于|公告|通知|令」，在多页站点打印件里会**切进正文中部**
      —— 实测《投资相关法规/1 公司法.pdf》切在 75% 处（26231 字），把前 3/4 的条文（第一~二百多条）
      整段丢掉，只剩 99 条；真"站点头"只有几百字、不含条文。判据与 `canonic` 的 `_FOOT` 一致。
    """
    m = re.match(r"^.*?(?=(?:财政部|国家税务总局|国务院|海关总署)[^\n]{0,20}(?:关于|公告|通知|令))",
                 body, flags=re.S)
    if m and not _FOOT_BODY.search(m.group(0)):
        return body[m.end():]
    return body


_ANNEX = re.compile(
    r"^\s*(?:附件\s*\d|附\s*件\s*$|附表|免税目录|进口目录"
    # 清单/目录/名单常**以自身标题起头**、不带「附件N」标记
    # （实测《珠海市商事主体许可经营项目清单》：正文以「…清单」作小标题起，
    #   里面 一、~十八、 + 1. 的编号被当成条文，一份通知虚增到 411 条）
    r"|[^\n]{4,30}(?:清单|目录|一览表|汇总表|名单)\s*$"
    # 「一、<长标题>名单」这种**带序号的清单小标题**（前缀常超 30 字，上面那条够不着）
    # 实测《…公益性社会组织捐赠税前扣除资格名单的公告》：正文「一、2022年度—2024年度
    # 符合…资格的公益性社会组织名单」后面跟几百个「1.xx基金会」，全被当成条文。
    # 要求**行首是序号**，避免误伤正文里以「…清单」结尾的条文（如「报送的资料清单」）。
    r"|[一二三四五六七八九十百]+、\s*[^\n]{2,60}(?:清单|目录|一览表|汇总表|名单)\s*$)")
# 表单/报表特征：附件是申报表、填写说明、清单时，里面的「一、二、」是填报说明不是条文
# 只留**真表单**特征词。别用「金额」「序号」「纳税人名称」这类 —— 政策正文里也会出现
# （实测《技术创新项目扶持计划操作规程》正文写着「资助金额」，用「金额」判会把整份规程误排除）
_FORM_MARK = re.compile(r"填写说明|填报说明|申报表|申报附列资料|附列资料|税源明细表|"
                        r"金额单位|纳税人识别号")
# 章标题：附件里出现「第X章 总则」这种**行首 + 短标题**的，附件本身就是一份成建制的文件。
# 表格/清单不可能有章标题，而正文里偶然出现「填写说明/申报表」这类表单词却极常见——
# 所以章结构要**先于**表单特征词判定（用户 2026-10-10）。
# 实测《深外管[2019]19号》附件《…外汇管理改革试点实施细则》因正文里有一处「填写说明」
# 被判成表格，79 条正文全丢；《国家税务总局公告2022年第7号》的《个人所得税专项附加扣除
# 操作办法(试行)》30 条同理全丢。
# 行首限「第X章」且标题 ≤20 字，避免把表格单元格里引用的「第三章第X条…」当成章标题。
_CHAPTER = re.compile(r"(?m)^\s*第[一二三四五六七八九十]+章\s*[^\n]{0,20}$")
_CIRC = re.compile(
    r"^(.+?(?:\[[^\]]*\]第?\d+号"                       # 财税[2001]10号 / 粤澳深合管秘[2023]3号
    r"|(?:公告|通告|令)\s*\d{4}\s*年第?\s*\d+\s*号"      # 国家税务总局公告2023年第35号
    r"|文件\s*\d{4}\s*年第?\s*\d+\s*号))")               # 横琴…财政局文件2024年第2号


_BODY_START = re.compile(
    r"^(?:各[一-龥、，]{2,20}[：:]$"                      # 发文对象：各相关单位：
    r"|[一-龥]{2,12}(?:省|市|区|县|局|部|委员会|人民政府)[^\n]{0,20}[：:]$"
    r"|第[一二三四五六七八九十百零\d]+条"
    r"|一、"
    r"|根据《)")


# EY 的 Part C 区块（录入日期/录入人/版权声明）
_EY_PARTC = re.compile(r"Date of Data[\s\S]*?(?:internal use\s*only\.?|Proprietary[^\n]*|©[^\n]*)", re.S)


def _drop_ey_partc(body: str) -> str:
    """只去掉 EY 的 Part C 区块，**保留其后可能存在的附件正文**。

    ⚠ 不能在 `body.split("Part C")[0]` 处硬切：实测《深圳市工业和信息化局技术创新项目
    扶持计划操作规程》整份（78 条）就排在 Part C **之后** —— 硬切会把整份文件丢掉，
    一份 18 页的规程只切出 4 条。
    """
    return _EY_PARTC.sub("", body)


def _body_after_metahead(raw: str) -> str:
    """版面变体下找正文起点：跳过 EY 的元数据块。

    元数据是「标签/取值」交替且**取值形态任意**（Published / 2022 / CTRE2022164 / 有效…），
    没法靠"像不像值"来判。可靠的是**正文起点本身有特征**：发文对象（…：）、首条（一、/第X条）、
    或「根据《…》」开篇。
    """
    lines = raw.splitlines()
    for i, l in enumerate(lines):
        s = l.strip()
        if i < 6:                      # 开头几行是 EY 声明，不可能在这里
            continue
        if _BODY_START.match(s):
            return "\n".join(lines[i:])
    return raw                          # 认不出就整篇当正文（好过丢掉）


# 附件常以「现将…公告/通知如下」起头，且**不在文首**（文首那次是本文的开场白）
_ANNEX_OPENING = re.compile(r"现将[^\n]{0,25}(?:公告|通知|公布)如下")


def split_annex_by_opening(body: str) -> tuple[str, str]:
    """有些 PDF 把**另一份文件当附件**附在后面（用户 2026-09-29：「这是一个文件，
    后面的是附件内容」）。

    实测《关于横琴粤澳深度合作区有关管理体制的决定》后面跟着「现将执委会9个工作机构
    职责公告如下：一、行政事务局职责…」——那是附件，不是本文条文。不分离的话，附件
    条文会被冠上本文文号，**出处就是错的**（不只是歧义）。全库 166 份中 10 份有此形态。

    判据：`现将…公告/通知如下` 出现在**文档 30% 之后**（文首那次是本文开场白，不算）。
    """
    m = None
    for cand in _ANNEX_OPENING.finditer(body):
        if cand.start() > max(300, len(body) * 0.3):
            m = cand
            break
    if not m:
        return body, ""
    # 回退到该行行首，避免把前半句切碎
    start = body.rfind("\n", 0, m.start()) + 1
    return body[:start], body[start:]


def _annex_kind(tail: str) -> str:
    """附件是「文件」还是「表格/清单」。前者要收录成条文，后者只单独留存。"""
    # **章结构优先**：有「第X章」的必是文件。判据顺序很重要——表单特征词会误命中正文
    # （《深外管[2019]19号》细则里一处「填写说明」→ 79 条正文全丢，用户 2026-10-10）。
    if _CHAPTER.search(tail):
        return "doc"
    if _FORM_MARK.search(tail):
        return "table"
    # **先看附件自己的标题**：写着「…指导目录 / …产业目录 / …清单 / …名单」的就是目录。
    # 少了这条会把目录条目当条文收录（实测《横琴新区产业发展指导目录》211 条、
    # 《横琴粤澳深度合作区鼓励类产业目录》199 条）—— 它们的条目够长（约 60 字），
    # 光靠"平均段长"这个判据拦不住。
    head = "\n".join(tail.splitlines()[:4])
    if re.search(r"^\s*[^\n]{4,30}(?:目录|清单|一览表|汇总表|名单)\s*$", head, re.M):
        return "table"
    segs = [s for s in re.split(r"(?=第[一二三四五六七八九十百零\d]+条|[一二三四五六七八九十百]+、)", tail) if s.strip()]
    avg = (sum(len(s) for s in segs) / len(segs)) if segs else 0
    return "doc" if (len(segs) >= 3 and avg >= 60) else "table"


_JIEDU = re.compile(r"(?m)^[^\n]{0,80}的解读\s*$")


def _drop_ey_jiedu(raw: str) -> str:
    """砍掉 EY 件末尾附的「关于《…》的解读」门户页。

    那页是税务总局官网的政策解读（【发布日期】/【来源】…一、该公告出台的背景是什么？），
    不是条文。实测《公告2012年第35号》修复附件截断后，解读页的「一、」「二、」
    被当成第八条之后的条文收进来（2026-12-11）。
    只认「…的解读」标题行且**下一段紧跟门户字段**，避免误伤正文里以「…的解读」收尾的句子。
    """
    m = _JIEDU.search(raw)
    if not m:
        return raw
    if "【发布日期】" in raw[m.end(): m.end() + 200] or \
            "【来源】" in raw[m.end(): m.end() + 200]:
        return raw[:m.start()]
    return raw


def split_annex(body: str) -> tuple[str, str, str]:
    """正文 / 附件分开。返回 (正文, 附件, 附件类型)；类型 doc / table / ""。

    **附件也收录**（用户 2026-09-29：「附件是文件的也要收录，记为某某文件附件」），
    按内容分两种：
      · **doc**   —— 附件本身是**带条文的文件**（实测《…三个政策措施》《…操作规程》，
                    以及附在《横琴管理体制决定》后的「执委会9个工作机构职责公告」）
                    → 切条收录，单元标成「附件 一」等，出处可辨
      · **table** —— 表格/清单/表单/申报表（免税目录、退税货物清单、申报表填写说明）
                    → 只单独留存，不产条文（切了会产出几百条假条文）

    判据（表格 vs 文件）：① 有表单特征词 → 表格；② 否则看**平均段长** ——
    政策条文的每段是整段（≥60 字），清单条目是短条目（「1.《中华人民共和国动物防疫法》」）。
    """
    # 「（注：…）」是 EY 的交叉引用注，注文里可能带「附表/附件/目录」等词，会被
    # _ANNEX 当成附件起点 —— 实测《穗财规字[2021]1号》正文首句即
    # 「（注：…参见财税[2019]31号文中 附表 。）」，整份《办法》因此被当成附件切掉，
    # 一条正文不留。→ **落在注区间内的行不参与附件判定**。
    note_spans = [m.span() for m in _ANNOT.finditer(body)]

    def _in_note(pos: int) -> bool:
        return any(a <= pos < b for a, b in note_spans)

    lines = body.splitlines()
    off = 0
    for i, l in enumerate(lines):
        # 「…特此公告。附件：」后跟「1.…表 2.…表」的附件清单：附件从**下一行**起算，
        # 本行（末条「八、本公告自…施行。特此公告。附件：」）留在正文里。
        # 不加这条，5 个表名会各成一条假条文（实测 公告2012年第35号 的 八-1~八-5）。
        if not _in_note(off) and re.search(r"附件\s*[:：]\s*$", l) and i + 1 < len(lines):
            tail = "\n".join(lines[i + 1:])
            return "\n".join(lines[:i + 1]), tail, _annex_kind(tail)
        if not _in_note(off) and _ANNEX.match(l):
            # **正文里的「附件N《X》」引用不是附件起点**。PDF 一行排不下时会断行，
            # 后半句从「附件1《农产品增值税…」起 —— 上一行「按照《通知》」还没说完，
            # 实测 公告2012年第35号 因此被砍在第三条中间，四~八条整段丢失（2026-12-11）。
            # 真附件总在段落边界上：前一行要么空、要么以句读收尾、要么本身就是「附件：」。
            prev = next((x.strip() for x in reversed(lines[:i]) if x.strip()), "")
            if prev and not re.search(r"[。；;：:！!？?）)】]$", prev) \
                    and not _ANNEX.match(prev) \
                    and re.match(r"^\s*附\s*件\s*\d+\s*\S", l):
                off += len(l) + 1
                continue
            tail = "\n".join(lines[i:])
            return "\n".join(lines[:i]), tail, _annex_kind(tail)
        off += len(l) + 1
    return body, "", ""


def strip_header_lines(body: str, title: str, circ: str) -> str:
    """去掉正文开头的公文头（标题行 + 文号行）——**在合并之前做**。

    原生公文的开头是：
        财政部 税务总局关于继续实施部分国家商品储备税收优惠政策的公告
        财政部 税务总局公告2023年第48号
        为继续支持国家商品储备,现将…
    前两行是抬头、不是条文；标题与文号已进文件元数据。若不在合并前去掉，
    会被并进「前言」，出现标题重复、文号粘连（用户 2026-09-28 指出要只留一个）。
    """
    lines = body.splitlines()
    out = []
    title_done = circ_done = False
    # 只比「年份+编号」：文件名写「国家税务总局」而正文常写「税务总局」，部委名比对会漏
    m = re.search(r"(\d{4})[^\d]{0,4}(\d+)\s*号", circ)
    year, num = (m.group(1), m.group(2)) if m else ("", "")

    def _is_circ_line(s: str) -> bool:
        return bool(year and re.fullmatch(r"[^\n]{0,30}号", s) and year in s
                    and re.search(rf"{re.escape(year)}[^\d]{{0,4}}{re.escape(num)}号", s))

    def _cut_circ(s: str) -> str:
        if not year:
            return s
        m2 = re.search(rf"{re.escape(year)}[^\d]{{0,4}}{re.escape(num)}号", s)
        return s[m2.end():] if m2 else s

    for i, l in enumerate(lines):
        s = l.strip()
        if not s:
            out.append(l); continue
        if i < 12:
            # ① 标题：剥前缀（公文头可能「[部委] 标题 文号 发文对象」全挤一行）
            if not title_done and title and title in s:
                title_done = True
                # 标题**前面**的部委名（「财政部 税务总局关于…」里的前缀）也是抬头，一并丢
                s = s[s.find(title) + len(title):]
                if not s.strip():
                    continue
            # ② 文号：独立成行则丢，贴在别处则剥 —— 与标题分开判断，互不遮挡
            if not circ_done and s.strip():
                if _is_circ_line(s.strip()):
                    circ_done = True
                    continue
                cut = _cut_circ(s)
                if cut != s:
                    circ_done = True
                    s = cut
                    if not s.strip():
                        continue
        out.append(s)
    return "\n".join(out)


_SORT_PREFIX = re.compile(r"^\d+\s+")          # 文件名常带排序前缀，如「0 关于…的通告」


def doc_no_from_name(stem: str, body: str = "") -> str:
    """定文号：**文件名 → 标题兜底**。正文里的号一律不采信。

    文号务必别取错：
      - 文件名开头的「0」「1」是**排序前缀**，不是文号
      - 正文里的号多是**引用别人**。实测《深圳市非营利组织免税资格申请指引》正文开头就写着
        「（财税[2018]13号）」—— 那是它引用的文件，它自己并没有文号。此前拿正文兜底会
        把标题也截成「申请指引」。**引用 ≠ 本文文号，所以正文一律不看**
    真没有文号的（如上述申请指引、深圳综合申报通告），只能拿标题当标识 ——
    否则每条会挂个「0」这种毫无意义的出处。
    """
    stem = _SORT_PREFIX.sub("", stem).strip()
    m = _CIRC.match(stem)
    return m.group(1).strip() if m else stem


# 注：EY 导出件的 Part A 元数据（Type of Tax / Sub-Type / Topic / Issuing Body …）**已弃用**。
# 理由（用户 2026-09-28）：那是 EY 自己的内部口径、不是权威分类，且这批素材很多文件并非 EY 件。
# 分类一律从**条文正文**自行分析；文号/名称取自文件名。


def strikeouts(doc) -> list[str]:
    """红线 = 你画的 StrikeOut 批注（作者 Steven-MZ.Sun）。返回被划文字（归一化）。"""
    out = []
    for pg in doc:
        if not pg.annots():
            continue
        for a in pg.annots():
            if a.type[1] == "StrikeOut":
                # 既要**合并串**（一条红线整条划掉时判"已作废"），又要**单行**（一条红线常同时
                # 压住两三条，如 25号 的"三、…"+"四、…"，只有按行才与各条对得上、不整条匹配）。
                txt = struck_text(pg, a.rect)
                blob = norm(txt)
                if len(blob) >= 3:
                    out.append(blob)
                for ln in txt.splitlines():
                    t = norm(ln)
                    if len(t) >= 3:
                        out.append(t)
    return out


def clean_body(text: str) -> list[str]:
    """去页码/页眉页脚噪声，合并版面硬换行（中文会被按版心宽度劈开）。"""
    lines = []
    for l in text.splitlines():
        s = l.strip()
        if not s or _PAGENO.match(s) or s.startswith(_JUNK):
            continue
        lines.append(s)
    merged, buf = [], ""
    for l in lines:
        m = _CLAUSE.match(l)
        if (m and m.group(1).startswith("第") and buf
                and not _SENT_END.search(buf) and not _CH_TAIL.search(buf)):
            # 「《暂行条例》\n第七条的…」——版面换行把引用劈开了，不是新条，继续合并。
            # 但 buf 是章标题（「第二章企业技术中心认定」）时，后一行必是新条：
            # 网页打印件里章标题不带标点，若不特判会把「第五条」并进上一条（实测 39 号令
            # 第五条/第十一条/第十五条/第二十一条 四条整条丢失）。
            m = None
        if buf and (m or _SENT_END.search(buf)):
            merged.append(buf); buf = l
        else:
            buf = (buf + l) if buf else l
    if buf:
        merged.append(buf)
    return merged


# 缓冲区**末尾**是章标题（`buf` 是逐行拼接的，不含换行）——
# 网页打印件里章标题后面直接跟条号、中间没有标点，光看 _CHAPTER.match(buf) 判不到。
_CH_TAIL = re.compile(r"第[一二三四五六七八九十]+章[\s　]*[^\n。；：]{0,20}$")


# 条号不一定在行首：PDF 常把「一、…。二、…。」抽成一整行，必须在句中再切一刀。
# 只认「句末标点后的条号」，避免误切正文里引用的「一、」
_INNER = re.compile(
    r"(?<=[。；：:])(?=(?:第[一二三四五六七八九十百零\d]+条|[一二三四五六七八九十百]+、"
    r"|\d+[．.]|[（(][一二三四五六七八九十]+[)）]))")


def cut_clauses(segs: list[str]) -> list[dict]:
    """切条：一、/第X条 为一级；1．/（一） 为二级，归属最近的上级。"""
    exploded = []
    for seg in segs:
        exploded.extend(p for p in _INNER.split(seg) if p.strip())
    segs = exploded
    recs, parent, cur = [], "", None
    for seg in segs:
        m = _CLAUSE.match(seg)
        if m:
            if cur:
                recs.append(cur)
            mk = m.group(1).rstrip("、.．")
            if re.match(r"^(第[一二三四五六七八九十百零\d]+条|[一二三四五六七八九十百]+)$", mk):
                parent = mk
                unit = mk
            else:
                unit = f"{parent}-{mk}" if parent else mk
            cur = {"unit": unit, "marker": m.group(1), "text": seg}
        else:
            if cur:
                cur["text"] += seg
            else:
                recs.append({"unit": "", "marker": "", "text": seg})
    if cur:
        recs.append(cur)
    return recs


_TAIL_LINE = re.compile(r"[一-鿿]{2,20}\d{4}年\d{1,2}月\d{1,2}日$")


def status_of(full_text: str, dead: list[str]) -> str:
    n = norm(full_text)
    # 条文尾常粘「发文机关+日期」落款（如 25号 四 尾粘"财政部 税务总局2020年5月13日"）。
    # 红线划的是正文，落款不该把它从"已作废"降成"部分作废"。故同时拿"去落款"文本比。
    n2 = _TAIL_LINE.sub("", n)
    cands = (n,) if n2 == n else (n, n2)
    # 已作废：整条被划（相等），或**整条落在某条红线的合并串里**（红线跨了该条的多个视觉行时，
    # 逐行拆出的只是半截，但合并串里含完整该条 —— 如实测 25号 的"四"）。
    if any(d == c or (len(c) >= 10 and c in d) for d in dead for c in cands):
        return "已作废"
    if any(d in c for d in dead for c in cands):
        return "部分作废"
    return "有效"


# EY 数据库加的「（注：…）」交叉引用注。**它在列举别的文件名**，里面的税种不是本文的。
# 实测《财税[2014]51号》（增值税/消费税）因注里写着「关于平潭营业税政策的通知，另请参阅…」
# 被误归了「营业税」。全库 32 份带这类注。
_ANNOT = re.compile(r"[（(]\s*注\s*[:：][^）)]{0,600}[）)]?", re.S)


def strip_annot(text: str) -> str:
    """去掉交叉引用注——**只用于判定，不改条文文本**（注里可能带「本文第X条已被废止」）。"""
    return _ANNOT.sub("", text)


def taxes_of(text: str, title_taxes: list[str]) -> tuple[list[str], bool]:
    """条文级税种。返回 (税种列表, 是否来自文件标题兜底)。

    ① 以**条文正文**为准；
    ② 条文明文没写税种时，才用**文件标题**兜底（如「…有关企业所得税税务处理问题的通知」）
       —— 标题是官方名称，不是 EY 的元数据。来源会标出，不静默编造。
    刻意**不用** EY 的 Type of Tax：那是 EY 内部口径，这批素材还很多不是 EY 件。
    """
    # 判税种时先剥掉「（注：…）」交叉引用注 —— 那是**在列举别的文件名**，
    # 里面的税种不是本文的（实测《财税[2014]51号》因注里提「平潭营业税政策」被误归营业税）。
    scan = strip_annot(text)
    hit = [t for t in TAXES if t in scan]
    for alias, std in TAX_ALIAS.items():          # 旧称也要认（如「土地使用税」=「城镇土地使用税」）
        if alias in scan and std not in hit:
            hit.append(std)
    if hit:
        return hit, False
    return [t for t in title_taxes], bool(title_taxes)


def rules_of(text: str) -> list[str]:
    """一条条文可以属于**多个**处理规则（用户 2026-09-28）。

    如「不征收过户环节的证券交易印花税」既在「产权转移」也在「免征项目」。
    一条都没命中才落「一般规定」。
    """
    hit = [n for n, kws in RULES if any(k in text for k in kws)]
    return hit or ["一般规定"]


def subjects_of(blob: str, table=None) -> list[str]:
    return [n for n, ws in (table or SUBJECTS) if any(w in blob for w in ws)]


# 扫描件 OCR：部分"法规"是**整页扫描图**（文字层为空），如《东财规[2021]1号》
# 《佛财法[2021]8号》——《办法》正文全是图片，不 OCR 就一条都抽不出。
# 用 macOS 自带的 Vision 框架（scripts/ocr_mac.swift，无需装 tesseract）。
# 首次用时自动 swiftc 编出 scripts/ocr_mac（缺 swiftc / 非 mac 则静默跳过 OCR）。
_OCR_BIN = Path(__file__).resolve().parent / "ocr_mac"
_OCR_SRC = Path(__file__).resolve().parent / "ocr_mac.swift"
_ocr_ready = None


def _ensure_ocr() -> bool:
    global _ocr_ready
    if _ocr_ready is None:
        _ocr_ready = False
        if _OCR_BIN.exists():
            _ocr_ready = True
        elif _OCR_SRC.exists():
            try:
                subprocess.run(["swiftc", "-O", str(_OCR_SRC), "-o", str(_OCR_BIN)],
                               capture_output=True, timeout=300)
                _ocr_ready = _OCR_BIN.exists()
            except Exception:
                _ocr_ready = False
    return _ocr_ready


def _is_garbled(t: str) -> bool:
    """文字层**乱码**判据。

    两类坏文本层（内嵌子集字体缺 ToUnicode 映射）：
      1. 抽到西里尔/天城文码位乱码（《财税…2020年第25号》631 字）；
      2. 更隐蔽的一种：**映射到合法但错误的字符**（`境外机构投䍺㘻境内䇷券`、Hangul`ㅢㄖᆇ`、
         Coptic`ⲫ`、Sinhala`ඈ`、Bopomofo`ㄖ`…），按"非CJK占比"判会漏（《人民银行 外管局
         公告2020年第2号》附件页）。
    判据：**出现中文法律文书绝不可能有的外来脚本字符** → 乱码；或正常字符占比过低。
    """
    s = t.strip()
    if not s:
        return False
    if _FOREIGN.search(s):
        return True
    good = sum(1 for c in s if '一' <= c <= '鿿'
               or '＀' <= c <= '￯'                       # 全角
               or (c.isascii() and (c.isalnum() or c in " \n\t.,;:()[]{}%*-/+=&'\""))
               or c in "、。，；：（）《》〈〉「」“”‘’！？…—·【】％")
    return good / len(s) < 0.6


# 中文法律/税务文书里绝不可能出现的外来脚本（用来识别"映射到合法错字"的坏字体）
_FOREIGN = re.compile(
    "[֐-׿"      # 希伯来
    "؀-ۿ"       # 阿拉伯
    "܀-ݏݐ-ݿހ-޿"   # 叙利亚/阿拉伯补充/塔纳
    "ऀ-෿"       # 天城文…僧伽罗（印度诸文字）
    "฀-໿"       # 泰文/老挝
    "ༀ-࿿"       # 藏文
    "က-႟"       # 缅甸文
    "Ⴀ-ჿⴀ-⴯"                # 乔治亚
    "ᄀ-ᇿ㄰-㆏가-힯"   # 韩文（字母/兼容字母/音节）
    "ሀ-፿"       # 埃塞俄比亚
    "ក-៿"       # 高棉
    "Ⲁ-⳿"       # 科普特
    "㄀-ㄯ"       # 注音
    "]")



_OCR_FIX = re.compile(r"(?:(?<=[。；：])|^)\s*一二[、，,]", re.M)


def _ocr_fixups(s: str) -> str:
    """修 Vision OCR 的顽固误读：把「三、」读成「一二、」（实测 25号，
    300/450/600dpi 都一样）。只在**条号位置**（句末标点后或行首）才替换，
    避免误伤正文里的「一二」。"""
    return _OCR_FIX.sub("三、", s)


def page_text(pg) -> str:
    """取一页文字；文字层近乎空**或乱码**的页 → 渲染成图后走 OCR（缺 OCR 工具则原样返回）。

    ⚠ 乱码页**不要求内嵌图** —— 字体坏掉的页文字层仍是"矢量文本"、没有图，
    但它可以渲染成位图再 OCR（实测《人民银行 外管局公告2020年第2号》前 5 页乱码、其中 3 页无图）。
    """
    t = pg.get_text()
    if not _ensure_ocr():
        return t
    empty_scan = len(t.strip()) < 30 and bool(pg.get_images())
    if not (empty_scan or _is_garbled(t)):
        return t
    tmp = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            tmp = f.name
        pg.get_pixmap(dpi=300).save(tmp)
        r = subprocess.run([str(_OCR_BIN), tmp], capture_output=True, text=True, timeout=120)
        return _ocr_fixups(r.stdout) or t
    except Exception:
        return t
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


_APPEND_SCAN_RATIO = 0.5

# 「纯扫描页」判据用的空白归一化（与 reg_merge.dedup 同一思路：只吃空白、不碰正文用字）
_WS_ALL = re.compile(r"\s+")


def _normal_page(t: str) -> bool:
    """该页有**可用文字层**（非空、非乱码）——即原生的、不需要 OCR 的那种。"""
    return len(t.strip()) >= 30 and not _is_garbled(t)


def _drop_appended_scan(pages: list[str], native: list[str]) -> int:
    """返回**保留页数**：EY 件若在 Part C 页之后接一段**纯扫描页**（文字层空白/乱码、靠 OCR 出字），
    且这段的 OCR 文本与 Part C 之前的**原生文字层**高度重合 → 判为「同一份文件又附了一遍扫描件」，
    整段弃之。否则原样保留（附在 Part C 之后的附件正文是真的新内容，不能切）。

    实测（全库 2363 份清单）：符合「Part C 后有纯扫描页」的 **20 份**里，只有
    《财税[2020]48号》重合（0.687，28 条里 13 条是重复），次高 0.265（《工信部联重装[2021]157号》，
    它 Part C 后附的是**免税进口商品清单**，属新内容）→ 阈值 0.5 把两类干净分开。

    **只截尾**：前面的条文下标不变 → 已判结果（`all-class.json`）不受影响。
    """
    n = len(pages)
    if not any("Part C" in t for t in native):
        return n
    pidx = next(i for i, t in enumerate(native) if "Part C" in t)
    tail = []
    for i in range(pidx + 1, n):
        if _normal_page(native[i]):
            break
        tail.append(i)
    # 后面还有原生页 → 不是「尾部整段附录像件」，保守不动
    if not tail or tail[-1] != n - 1:
        return n
    head = _WS_ALL.sub("", "\n".join(native[:pidx + 1]))[:6000]
    tail_txt = _WS_ALL.sub("", "".join(pages[i] for i in tail))[:6000]
    if not head or not tail_txt:
        return n
    if difflib.SequenceMatcher(None, head, tail_txt).ratio() >= _APPEND_SCAN_RATIO:
        return tail[0]
    return n


# 站点「网页打印件」页面：导航/侧栏/页脚在文本层里**每条连排 4 次**（无障碍/打印渲染层），
# 真公文页不会出现同一行连排 3 次以上。实测《发改委令第49号 对外投资管理办法》第 1 页 =
# 发改委网站整页打印：140 行里 120 行属于「重复 4 次」的块，首页导航、成品油调价侧栏、
# 页脚模板全混进来，会被切成条文进库、污染检索。判据用「重复块行数占比」而非关键词，
# 只在**确实像网页打印件**的页生效 → 正常文档页一行不动。
_FRAME_DUP_MIN = 3
_FRAME_RATIO = 0.3
_PROSE_PUNCT = re.compile(r"[，。；：、]")
# 公文体短行（成文日期、署名、生效句）本来就没有句读，上面的「够长且有标点」会误删。
# 实测 39 号令：删掉「年2月1日起施行」后正文变成「现予公布,自2026」+ 后续页直接粘上。
_OFFICIAL_SHORT = re.compile(
    r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|起施行\s*$"
    r"|^\s*(?:主\s*任|部\s*长|局\s*长|署\s*长|厅\s*长|省\s*长|市\s*长|县\s*长|总\s*理)\s*[：:]")


def _strip_site_frame(t: str) -> str:
    """网页打印件页 → 去掉渲染层重复块，只剩像公文的行；普通页原样返回。"""
    lines = [l.strip() for l in t.splitlines() if l.strip()]
    if len(lines) < 20:
        return t
    runs: list[tuple[int, int]] = []
    i = 0
    while i < len(lines):
        j = i + 1
        while j < len(lines) and lines[j] == lines[i]:
            j += 1
        runs.append((i, j))
        i = j
    dup = sum(j - i for i, j in runs if j - i >= _FRAME_DUP_MIN)
    if dup / len(lines) < _FRAME_RATIO:
        return t
    out = []
    for i, j in runs:
        if j - i >= _FRAME_DUP_MIN:          # 渲染层重复块（导航/标题/侧栏）整块丢
            continue
        line = lines[i]
        # 残留的框架行：够长且有句读才留（真公文的「第X号令/附件：」这类短标签由
        # 文件名与后续条文覆盖，丢了不影响入库）
        if ((len(line) >= 8 and _PROSE_PUNCT.search(line))
                or _OFFICIAL_SHORT.search(line.translate(str.maketrans(_RADICALS)))):
            out.append(line)
    return "\n".join(out)


def _ocr_coords(img_path: str) -> list[tuple]:
    """带坐标 OCR：每行 (x0,y0,x1,y1,text)，坐标归一化 0-1、原点左下。"""
    try:
        r = subprocess.run([str(_OCR_BIN), "--coords", img_path],
                           capture_output=True, text=True, timeout=120)
    except Exception:
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        head, sep, txt = line.partition("\t")
        if not sep:
            continue
        try:
            x0, y0, x1, y1 = (float(v) for v in head.split())
        except ValueError:
            continue
        out.append((x0, y0, x1, y1, txt))
    return out


def struck_text(pg, rect) -> str:
    """批注矩形内的文字。

    ⚠ **乱码页**不能用文本层（那层是坏的、取出来是乱码），须渲染成图 + 带坐标 OCR，
    再取与该矩形相交的行。否则 StrikeOut 批注与 OCR 后的正文对不上、作废判不出
    （实测《财政部 税务总局公告2020年第25号》两条红线全漏）。
    """
    raw = pg.get_text("text", clip=rect)
    if not _is_garbled(pg.get_text()) or not _ensure_ocr():
        return raw
    W, H = pg.rect.width, pg.rect.height
    tmp = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            tmp = f.name
        pg.get_pixmap(dpi=300).save(tmp)
        sel = []
        for x0, y0, x1, y1, s in _ocr_coords(tmp):
            lx0, lx1 = x0 * W, x1 * W                 # Vision 归一化(原点左下) → PDF 点(原点左上)
            ty0, ty1 = (1 - y1) * H, (1 - y0) * H
            if ty0 < rect.y1 and ty1 > rect.y0 and lx0 < rect.x1 and lx1 > rect.x0:
                sel.append(s)
        return _ocr_fixups("\n".join(sel)) if sel else raw
    except Exception:
        return raw
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def parse_pdf(p: Path) -> dict:
    doc = pymupdf.open(str(p))
    pages = [_strip_site_frame(page_text(pg)) for pg in doc]
    raw = canonic("\n".join(pages))
    dead = strikeouts(doc)
    is_ey = "Part B" in raw and "Part A" in raw
    if is_ey:
        # 有些 EY 件在 Part C 之后又附了一整份**同文的扫描件**（文字层空白 → 被 OCR）：
        # 不截尾的话同一份文件进库两遍、条文重复（实测《财税[2020]48号》28 条 = 15 + 13 重复）。
        keep = _drop_appended_scan(pages, [pg.get_text() for pg in doc])
        if keep < len(pages):
            raw = canonic("\n".join(pages[:keep]))
    raw = _drop_ey_jiedu(raw)                    # 先砍掉附在末尾的「…的解读」门户页
    meta_head, rest = split_meta_head(raw)       # 第三种形态：法律数据库导出件
    if is_ey:
        # EY 件只借它的 Part B（正文）；Part A 的元数据**弃用**——
        # 那是 EY 自己的分类口径，不是权威，且非 EY 件根本没有。
        head, part_b = raw.split("Part B", 1)
        # 不在 "Part C" 处硬切 —— 附件正文可能排在它之后（见 _drop_ey_partc）
        body = _drop_ey_partc(part_b)
        if len(body.strip()) < 200:
            # 版面变体：Part A/Part B 是**表单字段名、排在正文之后**（实测《深圳市地方金融
            # 监管局关于外商投资股权投资企业试点工作的补充通知》），照上面切会把正文全丢、
            # body 只剩「Attachment」。此时改用正文起点识别。
            body = _body_after_metahead(raw)
    elif meta_head:
        body = rest                              # 元数据头已剥离，正文里标题/文号还会再出现一次
    else:
        body = strip_web_prefix(raw)
    _stem = _SORT_PREFIX.sub("", p.stem).strip()        # 去排序前缀「0 」「1 」
    circ = doc_no_from_name(p.stem, body)               # 文号：文件名 → 正文 → 标题兜底
    title = _stem[len(circ):].strip(" -_") or _stem     # 名称 = 去掉文号前缀
    # 事件 = 主体 + 事项，**两者都进**（用户 2026-09-28）。必须在条文循环**之前**算好：
    # 条文的兜底主体要用这个合并结果，否则话题永远进不了事件层。
    # 事件两层（用户 2026-09-28「两个都进」）：
    #   ① 主体（单位/辖区）—— 关键词匹配文件名+标题
    #   ② 事项 —— 强特征词匹配正文；弱特征词**只认标题**
    # 通用政策文件（哪层都没命中）才退而用「标题事项」当事件名。
    # 主体：单位关键词（文件名+标题+正文，发文机关常只在正文）
    # + 辖区（只认文件名/标题/所在目录 —— 见 LOCALITY_DIRS 的说明）
    # 单位类：只认文件名+标题（正文绝不能用 —— 见 TOPIC_SUBJECTS 注释）
    # 事项类：可认正文（一条讲股权代持的条文，这份文件就是在讲它）
    subs = subjects_of(p.name + title) + subjects_of(p.name + title + "\n" + body[:1500],
                                                   TOPIC_SUBJECTS)
    # 发文机关：EY 件取 Part A 的 Issuing Body；否则从正文落款兜底
    issuer = (ey_issuer(head) if is_ey else "") or issuer_from_tail(body)
    loc = locality_hint(p, title, issuer)
    if loc and loc not in subs:
        subs = [loc] + subs
    # 大湾区：与"市/省"不同，它是**跨市政策包**，可与属地**并列**（用户 2026-09-30：
    # 「这批法规都是与大湾区有关 不是单纯的地方法规」→ 粤港澳大湾区与各市都进）。
    # 判据用文件名/标题/发文机关/**所在目录** —— 实测《东财规[2021]1号》标题里没有
    # "大湾区"（只在正文），但它在「4 大湾区相关法规」目录下。
    if "粤港澳大湾区" not in subs and (
            any("大湾区" in t for t in (title, p.name, issuer))
            or any("大湾区" in part for part in p.parts)):
        subs = subs + ["粤港澳大湾区"]
    for name, kws in TITLE_TOPICS:
        if any(k in title for k in kws) and name not in subs:
            subs = subs + [name]
    if not subs:
        topic = title_topic(title)
        if topic:
            subs = [topic]
    # 整份就是清单/目录的（标题以这些词结尾）：正文直接就是条目，没有任何内部标记
    # 可识别（实测《平潭综合实验区产业发展指导目录》：正文开头就是「一、高技术产业」
    # →「1.高清数字摄录机…」，标题只在 EY 元数据里）→ 整篇归附件，不产生条文。
    if re.search(r"(目录|清单|一览表|汇总表|名单)$", title or ""):
        return {"file": p.name, "sha8": hashlib.sha256(p.read_bytes()).hexdigest()[:8],
                "doc_no": circ, "doc_name": title, "ey": is_ey,
                "issuer": meta_head.get("发文机关", ""), "effective": meta_head.get("生效日期", ""),
                "validity": meta_head.get("时效性", ""), "clauses": [], "annex": body,
                "annex_kind": "table",          # 整份是目录 → 当表格留存
                "subjects": subs, "dead_count": 0}
    # 先按「后段出现 现将…公告如下」切掉当成附件附上的另一份文件，再对主文档应用附件标记规则
    main, by_opening = split_annex_by_opening(body)
    main, annex, kind = split_annex(main)
    if by_opening.strip():
        # 「现将…如下」后附的那份 —— 用户认定是本文附件，按其内容判是文件还是表格
        annex = "\n".join(x for x in (annex, by_opening) if x.strip())
        if kind != "table":
            kind = _annex_kind(by_opening)
    title_taxes = [t for t in TAXES if t in p.stem]      # 文件标题里点名的税种（官方名称）
    title_taxes += [v for k, v in TAX_ALIAS.items() if k in p.stem and v not in title_taxes]
    merged = clean_body(main)                            # 先合并版面硬换行
    # 抬头/文号要在**合并之后**剥：标题常被版心劈成两行（…完税凭证查验服 / 务工作的通告），
    # 按行比对会失效；合并后标题才完整。
    zone = min(3, len(merged))
    merged = [x for x in (strip_header_lines(s, title, circ) for s in merged[:zone])
              if x.strip()] + merged[zone:]
    recs = cut_clauses(merged)
    # 附件本身是**文件**的（kind=="doc"）→ 一并收录，单元统一标成「附件」
    # （用户 2026-09-29：「附件是文件的也要收录，记为某某文件附件」+「这个文件只有一个附件」）。
    # **附件只标一次**：里面的「一、二、三」是附件内部的条目编号，本就写在正文里，
    # 再拼进单元名会被读成"附件一、附件二…"（那是 N 个附件的意思）。
    if kind == "doc" and annex.strip():
        for r in cut_clauses(clean_body(annex)):
            r["unit"] = "附件"
            recs.append(r)
    for r in recs:
        r["status"] = status_of(r["text"], dead)
        r["taxes"], r["tax_from_title"] = taxes_of(r["text"], title_taxes)
        r["rules"] = rules_of(r["text"])

    # 兜底第三层：发文对象/定义/程序这类条款本身不点税种，但它所属文件通篇讲哪些税，
    # 它就属于那些税 —— 不该被孤立到"待归类"（用户 2026-09-28：发文对象界定适用对象、
    # 定义解释概念、程序要与实体在一起）。
    # ⚠ 但**不能**让"少数条文提到的税"污染整份文件 —— 实测《深圳经济特区城市更新条例》
    #   里只有 2 条提到「契税」（产权置换免征），整份 99 条全被标成契税，整桶失真；
    #   《消费税·收入》桶里一条消费税内容都没有，也是这么来的。
    #   → 只有该税种在本文件里**占相当比例**（≥30% 的条文提到它）才外溢。
    #   文件标题点名的税种已在 taxes_of 里兜底，不走这条。
    n_rec = len(recs) or 1
    doc_taxes = [t for t in dict.fromkeys(x for r in recs for x in r["taxes"])
                 if sum(1 for r in recs if t in r["taxes"]) / n_rec >= 0.3]
    for r in recs:
        if not r["taxes"] and doc_taxes:
            r["taxes"], r["tax_from_title"] = doc_taxes, True
        # 适用主体：条文里点名的优先，否则用文件层面的（这批是"特定单位"专用件）
        r["subjects"] = subjects_of(r["text"], TOPIC_SUBJECTS) or subs
    # 事件 = 主体 + 事项，**两者都进**（用户 2026-09-28）。
    # 如「上海市…地方教育附加征收管理办法」既属事件「上海市」，也属「地方教育附加」，
    # 这样"某事项跨地区分别怎么规定"才查得到。通用全国文件没有主体，就只有事项。
    return {
        "file": p.name, "sha8": hashlib.sha256(p.read_bytes()).hexdigest()[:8],
        "doc_no": circ, "doc_name": title, "ey": is_ey,
        "issuer": meta_head.get("发文机关", ""),
        "effective": meta_head.get("生效日期", ""),
        "validity": meta_head.get("时效性", ""),
        "clauses": recs, "annex": annex, "annex_kind": kind,
        "subjects": subs,     # 主体 + 事项合并（两者都进事件层）
        "dead_count": sum(1 for r in recs if r["status"] != "有效"),
    }


def line_of(r: dict, doc_no: str, subjects: list[str] | None = None) -> str:
    """一条条文一行。

    必须带**适用主体**：这批是特定单位专用规则，脱离主体就会被当成通用税法误用。
    """
    lab = r["unit"] or "前言"
    tag = {"已作废": " 「已作废」", "部分作废": " 「部分作废」"}.get(r["status"], "")
    who = subjects if subjects is not None else r.get("subjects") or []
    scope = f"  〔仅适用：{'/'.join(who)}〕" if who else "  〔适用主体未识别〕"
    src = "  〔税种依文件标题〕" if r.get("tax_from_title") else ""
    return f"【{doc_no} {lab}】{r['text']}{tag}{scope}{src}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", help="素材目录（递归取 *.pdf）")
    ap.add_argument("--files", nargs="*", default=[], help="直接指定文件（给出时忽略 --src）")
    ap.add_argument("--files-from", default="", help="从文件读路径清单（每行一个）。"
                                                     "**文件名常带空格，用这个而不是 shell 展开**")
    ap.add_argument("--out", default=str(Path.home() / "ng-regs"))
    ap.add_argument("--batch", default="", help="批次名（默认取源目录名）。**每批独立存放，避免互相覆盖**；"
                                                "最终跨批合并是单独一步")
    ap.add_argument("--dump-clauses", default="", help="把待判条文导出成 JSONL（含稳定 id 与关键词候选），"
                                                       "供语义判定；之后用 --classification 回填")
    ap.add_argument("--classification", default="", help="语义判定结果 JSON（id → {taxes,rules,subjects}），"
                                                         "覆盖关键词判定；没判到的条仍用关键词兜底")
    a = ap.parse_args()

    if a.files_from:
        docs = [Path(x.strip()) for x in Path(a.files_from).read_text(encoding="utf-8").splitlines()
                if x.strip() and not x.strip().startswith("#")]
        src_label = f"清单 {Path(a.files_from).name}"
        batch = a.batch or Path(a.files_from).stem
    elif a.files:
        docs = [Path(f) for f in a.files]
        src_label = "、".join(p.parent.name for p in docs[:1])
        batch = a.batch or (docs[0].parent.name if docs else "batch")
    elif a.src:
        src = Path(a.src)
        src_label = str(src)
        docs = sorted(p for p in src.rglob("*.pdf") if not p.name.startswith("._"))
        batch = a.batch or src.name
    else:
        ap.error("需要 --src 或 --files")
    out = Path(a.out) / batch
    # 批次是**整体重算**的：先清空该批次目录，否则上轮的产物会残留成过期文件
    # （实测：改了主体判定后，旧运行留下的「军队军工.md」（92 条）仍在目录里，
    #   看着像还在误判，实际是脏数据）。
    if out.exists():
        import shutil
        shutil.rmtree(out)
    print(f"扫描 {len(docs)} 份 PDF …（{src_label}）→ 批次「{batch}」")

    parsed, errors = [], []
    for i, p in enumerate(docs, 1):
        try:
            parsed.append(parse_pdf(p))
        except Exception as e:      # noqa: BLE001
            errors.append((p.name, f"{type(e).__name__}: {e}"))
        if i % 10 == 0:
            print(f"  {i}/{len(docs)}")

    # ---- 文号消歧（用户 2026-09-28 方案A）----
    # 同一文号可能被多份文件共用（实测：深圳「公告2018年第2号」被 10 份共用，
    # 是 2018 年规范性文件批量修正时共用的公告号）。此时光有文号指不出唯一文件，
    # 【公告2018年第2号 第三条】是歧义的。**只在重复处**补短标题，其余保持原样。
    _counts = collections.Counter(d["doc_no"] for d in parsed)
    for d in parsed:
        if _counts[d["doc_no"]] > 1:
            d["display_no"] = f"{d['doc_no']}·{short_title(d['doc_name'])}"
            d["ambiguous"] = True
        else:
            d["display_no"] = d["doc_no"]
            d["ambiguous"] = False

    # ---- 语义判定（提取 / 判定分离；用户 2026-09-30「所有层级分类都要看语义」）----
    # 关键词判出来的 税种/规则/主体 只当**候选/兜底**；若给了 --classification，
    # 以语义判定结果**覆盖**之。每条给稳定 id = <文件sha8>_<条文序号>，供 LLM 判定与回填。
    for d in parsed:
        for i, r in enumerate(d["clauses"]):
            r["id"] = f"{d['sha8']}_{i}"
    if a.classification:
        cmap = json.loads(Path(a.classification).read_text(encoding="utf-8"))
        for d in parsed:
            for r in d["clauses"]:
                c = cmap.get(r["id"])
                if not c:
                    continue                      # 没判到的仍用关键词兜底
                for k in ("taxes", "rules", "subjects"):
                    if k in c:
                        r[k] = c[k]
                r["semantic"] = True
    # 营业税**已废止**（2016-05-01 营改增全面推开）—— 涉营业税的条文一律标作废
    # （用户 2026-10-01：「所有营业税都作废」）。放在判定回填之后，以最终税种为准。
    for d in parsed:
        for r in d["clauses"]:
            if "营业税" in r["taxes"]:
                r["status"] = "已作废"
        d["dead_count"] = sum(1 for r in d["clauses"] if r["status"] != "有效")
    if a.dump_clauses:
        rows = [{"id": r["id"], "doc": d["display_no"], "doc_name": d["doc_name"],
                 "unit": r["unit"], "text": r["text"], "status": r.get("status", ""),
                 "kw_taxes": r["taxes"], "kw_rules": r["rules"], "kw_subjects": r["subjects"]}
                for d in parsed for r in d["clauses"]
                if r["unit"] or len(r["text"]) >= 12]
        Path(a.dump_clauses).write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in rows), encoding="utf-8")
        print(f"  已导出待判条文 {len(rows)} 条 → {a.dump_clauses}")

    # ---- 附件（表格/目录）：不参与条文层，但**单独留存**，不悄悄丢 ----
    # 只有**表格/清单类**附件单独留存；文件类附件已并入条文（单元名带「附件 」）
    annex_docs = [d for d in parsed if d["annex"].strip() and d.get("annex_kind") != "doc"]
    for d in annex_docs:
        f = out / "附件" / f"{d['doc_no']}.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(
            f"# {d['doc_no']} 附件\n\n"
            f"> 原件中的表格/目录（如免税目录、装备清单），**非条文**，条文层不收录。\n"
            f"> 源文件：{d['file']}\n\n```\n{d['annex']}\n```\n", encoding="utf-8")

    # ---- 第 1 层：按税种 / 处理规则 ----
    tax_rule: dict[tuple, list] = collections.defaultdict(list)
    # ---- 第 2 层：按事件 ----
    by_event: dict[str, list] = collections.defaultdict(list)
    # ---- 待归类 ----
    unclassified = []
    no_subject = []      # 有税种归属、仅主体未识别
    no_tax = []          # 有主体归属、条文未涉税（如商事登记类程序条款）

    for d in parsed:
        for r in d["clauses"]:
            if not r["unit"] and len(r["text"]) < 12:
                continue                     # 纯噪声行
            # 事件层：条文级主体 > 文件级主体 > 标题事项（通用政策文件）
            evs = r["subjects"] or d["subjects"] or []
            body = line_of(r, d["display_no"], subjects=evs)
            if r["taxes"]:
                for t in r["taxes"]:
                    for rule in r["rules"]:          # ← 一条可归入多个处理规则
                        tax_rule[(t, rule)].append((d["display_no"], body))

            else:
                # 不涉税不等于"没归属"：有主体的条文已在事件层落了户（用户 2026-09-28：
                # 程序要与实体在一起）。只有**税种和主体都没有**才算真待归类。
                if not evs:
                    unclassified.append((d["display_no"], body, "税种与主体都未识别"))
                else:
                    no_tax.append((d["display_no"], body))
            for s in evs:
                by_event[s].append((d["display_no"], r, body))
            # 待归类**只收真正没归属的**：已有税种分类的条文不算待归类，
            # 只是主体没识别出来 —— 单独统计，不混进待归类（否则报告误导）。
            if not r["taxes"] and not evs:
                unclassified.append((d["display_no"], body, "税种与主体都未识别"))
            elif not evs:
                no_subject.append((d["display_no"], body))

    # 写第 1 层
    for (t, rule), rows in sorted(tax_rule.items()):
        f = out / "按税种规则" / t / f"{rule}.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"# {t} · {rule}\n",
                 f"> 来自 {len({r[0] for r in rows})} 份法规，共 {len(rows)} 条条文\n"]
        cur_no = None
        for no, body in rows:
            if no != cur_no:
                lines.append(f"\n## {no}\n"); cur_no = no
            lines.append(f"- {body}\n")
        f.write_text("\n".join(lines), encoding="utf-8")

    # 写第 2 层（跨税种组合：事件 → 按税种分组）
    for subj, rows in sorted(by_event.items()):
        f = out / "按事件" / f"{subj}.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        taxes = sorted({t for _, r, _ in rows for t in r["taxes"]})
        lines = [f"# {subj}\n",
                 f"> 跨 {len(taxes)} 个税种：{' · '.join(taxes)}",
                 f"> 来自 {len({n for n, _, _ in rows})} 份法规，共 {len(rows)} 条条文\n"]
        def _section(title: str, pred) -> None:
            group = [(no, r, body) for no, r, body in rows if pred(r)]
            if not group:
                return
            lines.append(f"\n## 【{title}】\n")
            cur_no = None
            for no, r, body in group:
                if no != cur_no:
                    lines.append(f"\n### {no}\n"); cur_no = no
                lines.append(f"- {body}\n")

        for t in taxes:
            _section(t, lambda r, t=t: t in r["taxes"])
        # 不涉税的条文（如商事登记类程序条款）也要落在这里 ——
        # 否则事件文件头写着"共 N 条"，正文却少了一截，看着像丢了。
        _section("未涉税（同属该主体的其他规定）", lambda r: not r["taxes"])
        f.write_text("\n".join(lines), encoding="utf-8")

    # ---- 索引 ----
    total = sum(len(d["clauses"]) for d in parsed)
    # 作废数按**最终状态**统计（批注 StrikeOut + 营业税等全局作废规则都算）
    dead = sum(1 for d in parsed for r in d["clauses"] if r.get("status") in ("已作废", "部分作废"))
    idx = [f"# 法规知识库索引\n",
           f"> 生成 {datetime.date.today()} · 来源 {src_label}\n",
           f"| 项 | 值 |", f"|---|---|",
           f"| 法规文件 | {len(parsed)} 份（原生公文 {sum(1 for d in parsed if not d['ey'])} 份）|",
           f"| 条文本单元 | {total} 条 |",
           f"| 作废/部分作废 | {dead} 条 |",
           f"| 事件主体 | {len(by_event)} 个 |",
           f"| 含附件（单独留存）| {len(annex_docs)} 份 |",
           f"| 税种×规则 分类 | {len(tax_rule)} 个 |",
           f"| 解析失败 | {len(errors)} 份 |", ""]
    idx.append("## 文号清单\n")
    idx.append("| 文号 | 名称 | 条文 | 作废 | 事件 |")
    idx.append("|---|---|---|---|---|")
    for d in parsed:
        idx.append(f"| {d['display_no']} | {d['doc_name'][:28]} | {len(d['clauses'])} | "
                   f"{d['dead_count']} | "
                   f"{'/'.join(d['subjects']) or '—'} |")
    if no_tax:
        idx.append(f"\n## 未涉税条文（{len(no_tax)} 条，已归入事件层）\n")
        for no, body in no_tax[:30]:
            idx.append(f"- {body[:100]}")
    if no_subject:
        idx.append(f"\n## 主体未识别（{len(no_subject)} 条，已有税种归属）\n")
        for no, body in no_subject[:40]:
            idx.append(f"- {body[:100]}")
    if unclassified:
        idx.append(f"\n## 待归类（{len(unclassified)} 条）\n")
        for no, body, why in unclassified[:60]:
            idx.append(f"- `{why}` {body[:90]}")
    if errors:
        idx.append(f"\n## 解析失败（{len(errors)} 份）\n")
        for n, e in errors:
            idx.append(f"- {n} — {e}")
    (out / "_索引.md").write_text("\n".join(idx), encoding="utf-8")

    print(f"\n✓ 完成")
    print(f"  条文 {total} 条 | 作废 {dead} 条 | 事件 {len(by_event)} 个 | 分类 {len(tax_rule)} 个")
    print(f"  失败 {len(errors)} 份 | 待归类 {len(unclassified)} 条")
    print(f"  输出 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
