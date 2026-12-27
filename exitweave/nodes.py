"""VPNGate 节点加载与出口 IP 类型识别。

类型识别依次使用数据源显式标记、IP 信誉 API、ASN 分类。普通 ISP ASN
只能作为中等置信度的住宅线索，面板应展示置信度和来源供用户判断。
"""

from __future__ import annotations

import base64
import concurrent.futures
import csv
import http.client
import ipaddress
import json
import logging
import os
import re
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import config
from . import management_route

logger = logging.getLogger(__name__)

IP_CACHE_FILE = config.DATA_DIR / "ip_cache.json"
IP_CACHE_TTL = 7 * 24 * 60 * 60
CLASSIFICATION_VERSION = 3  # v3: 中文地点（ip-api lang=zh-CN），旧缓存失效重查
NODE_POOL_TTL = 72 * 60 * 60
NODE_POOL_FILE = config.DATA_DIR / "node_pool.json"
DELETED_NODES_FILE = config.DATA_DIR / "deleted_nodes.json"
# 负缓存：查不到/查不出类型的 IP 不要每轮刷新（10 分钟）都重查两个
# 供应商，否则 941 节点会形成请求风暴并触发供应商限流（403 冷却 24h）。
UNKNOWN_RETRY_TTL = 12 * 60 * 60   # 供应商有数据但类型未知：12 小时后再查
FAILED_RETRY_TTL = 60 * 60         # 供应商无数据/失败：1 小时后再查
ZH_RETRY_INTERVAL = 300            # 只缺中文地点时单独重试地点，不重查供应商
_cache_lock = threading.RLock()
_pool_lock = threading.Lock()
_enrich_lock = threading.Lock()  # 分类单飞：同一时间只跑一轮 enrich
_provider_lock = threading.Lock()
_provider_cooldowns: dict[str, float] = {}
_asn_cache: dict[str, tuple[str, float]] = {}
_DATACENTER_RE = re.compile(
    r"(?:\b(?:cloud|colo|colocation|data[ -]?center|hosting|servers?|vps)\b|softether)",
    re.IGNORECASE,
)

COUNTRY_TRANSLATIONS = {
    "Japan": "日本", "Korea Republic of": "韩国", "Korea": "韩国",
    "Republic of Korea": "韩国", "Thailand": "泰国", "United States": "美国",
    "United Kingdom": "英国", "Russian Federation": "俄罗斯", "Russian": "俄罗斯",
    "Viet Nam": "越南", "Vietnam": "越南", "China": "中国", "Taiwan": "台湾",
    "Taiwan Province of China": "台湾", "Hong Kong": "香港", "Singapore": "新加坡",
    "Malaysia": "马来西亚", "Indonesia": "印度尼西亚", "India": "印度",
    "Philippines": "菲律宾", "Australia": "澳大利亚", "New Zealand": "新西兰",
    "Canada": "加拿大", "Ukraine": "乌克兰", "France": "法国", "Germany": "德国",
    "Netherlands": "荷兰", "Sweden": "瑞典", "Norway": "挪威", "Spain": "西班牙",
    "Turkey": "土耳其", "South Africa": "南非", "Brazil": "巴西", "Argentina": "阿根廷",
    "Chile": "智利", "Mexico": "墨西哥", "Egypt": "埃及", "Romania": "罗马尼亚",
    "Poland": "波兰", "Kazakhstan": "哈萨克斯坦", "Georgia": "格鲁吉亚",
    "Mongolia": "蒙古", "Saudi Arabia": "沙特阿拉伯", "Iran": "伊朗", "Iraq": "伊拉克",
    "Colombia": "哥伦比亚", "Cambodia": "柬埔寨", "Ireland": "爱尔兰", "Italy": "意大利",
    "Switzerland": "瑞士", "Belgium": "比利时", "Austria": "奥地利", "Denmark": "丹麦",
    "Finland": "芬兰", "Portugal": "葡萄牙", "Greece": "希腊", "Czech Republic": "捷克",
    "Hungary": "匈牙利", "Israel": "以色列", "United Arab Emirates": "阿联酋",
    "UAE": "阿联酋", "Macao": "澳门", "Macau": "澳门", "Iceland": "冰岛",
    "Luxembourg": "卢森堡", "Lao People's Democratic Republic": "老挝", "Laos": "老挝",
    "Latvia": "拉脱维亚", "Croatia/Hrvatska": "克罗地亚", "Croatia": "克罗地亚",
    "Ecuador": "厄瓜多尔", "Estonia": "爱沙尼亚", "European Union": "欧盟",
    "Grenada": "格林纳达", "Lithuania": "立陶宛", "Slovenia": "斯洛文尼亚",
    "Slovakia": "斯洛伐克", "Serbia": "塞尔维亚", "Bulgaria": "保加利亚",
    "Peru": "秘鲁", "Uruguay": "乌拉圭", "Paraguay": "巴拉圭", "Bolivia": "玻利维亚",
    "Venezuela": "委内瑞拉", "Panama": "巴拿马", "Costa Rica": "哥斯达黎加",
    "Guatemala": "危地马拉", "Dominican Republic": "多米尼加", "Cuba": "古巴",
    "Jamaica": "牙买加", "Bahamas": "巴哈马", "Trinidad and Tobago": "特立尼达和多巴哥",
    "Qatar": "卡塔尔", "Kuwait": "科威特", "Oman": "阿曼", "Bahrain": "巴林",
    "Jordan": "约旦", "Lebanon": "黎巴嫩", "Yemen": "也门", "Pakistan": "巴基斯坦",
    "Bangladesh": "孟加拉国", "Sri Lanka": "斯里兰卡", "Nepal": "尼泊尔",
    "Myanmar": "缅甸", "Brunei": "文莱", "North Korea": "朝鲜",
    "Korea, North": "朝鲜", "Korea, South": "韩国", "Kenya": "肯尼亚",
    "Nigeria": "尼日利亚", "Ghana": "加纳", "Morocco": "摩洛哥", "Algeria": "阿尔及利亚",
    "Tunisia": "突尼斯", "Libya": "利比亚", "Ethiopia": "埃塞俄比亚", "Angola": "安哥拉",
    "Zambia": "赞比亚", "Zimbabwe": "津巴布韦", "Mozambique": "莫桑比克",
    "Madagascar": "马达加斯加", "Cameroon": "喀麦隆", "Senegal": "塞内加尔",
    "Uzbekistan": "乌兹别克斯坦", "Turkmenistan": "土库曼斯坦", "Tajikistan": "塔吉克斯坦",
    "Kyrgyzstan": "吉尔吉斯斯坦", "Afghanistan": "阿富汗", "Azerbaijan": "阿塞拜疆",
    "Armenia": "亚美尼亚", "Belarus": "白俄罗斯", "Moldova": "摩尔多瓦",
    "Albania": "阿尔巴尼亚", "North Macedonia": "北马其顿", "Montenegro": "黑山",
    "Bosnia and Herzegovina": "波斯尼亚和黑塞哥维那", "Cyprus": "塞浦路斯",
    "Malta": "马耳他", "Andorra": "安道尔", "Monaco": "摩纳哥", "Liechtenstein": "列支敦士登",
    "San Marino": "圣马力诺", "Vatican City": "梵蒂冈", "Fiji": "斐济",
    "Papua New Guinea": "巴布亚新几内亚", "Solomon Islands": "所罗门群岛",
    "Vanuatu": "瓦努阿图", "Samoa": "萨摩亚", "Tonga": "汤加", "Palau": "帕劳",
    "Marshall Islands": "马绍尔群岛", "Micronesia": "密克罗尼西亚",
    "New Caledonia": "新喀里多尼亚", "French Polynesia": "法属波利尼西亚",
    "Guam": "关岛", "Puerto Rico": "波多黎各", "Faroe Islands": "法罗群岛",
    "Greenland": "格陵兰", "Gibraltar": "直布罗陀", "Isle of Man": "马恩岛",
    "Jersey": "泽西岛", "Guernsey": "根西岛", "Bermuda": "百慕大",
    "Cayman Islands": "开曼群岛", "Aruba": "阿鲁巴", "Curacao": "库拉索",
    "Curaçao": "库拉索", "Saint Lucia": "圣卢西亚", "Barbados": "巴巴多斯",
    "Belize": "伯利兹", "Honduras": "洪都拉斯", "El Salvador": "萨尔瓦多",
    "Nicaragua": "尼加拉瓜", "Guyana": "圭亚那", "Suriname": "苏里南",
    "Bhutan": "不丹", "Maldives": "马尔代夫", "Timor-Leste": "东帝汶",
    "Seychelles": "塞舌尔", "Mauritius": "毛里求斯", "Botswana": "博茨瓦纳",
    "Namibia": "纳米比亚", "Uganda": "乌干达", "Tanzania": "坦桑尼亚",
    "Rwanda": "卢旺达", "Sudan": "苏丹", "Somalia": "索马里",
}
COUNTRY_CODE_ZH = {
    "AC": "阿森松岛", "AD": "安道尔", "AE": "阿联酋", "AF": "阿富汗", "AG": "安提瓜和巴布达", "AI": "安圭拉",
    "AL": "阿尔巴尼亚", "AM": "亚美尼亚", "AO": "安哥拉", "AQ": "南极洲", "AR": "阿根廷", "AS": "美属萨摩亚",
    "AT": "奥地利", "AU": "澳大利亚", "AW": "阿鲁巴", "AX": "奥兰群岛", "AZ": "阿塞拜疆", "BA": "波斯尼亚和黑塞哥维那",
    "BB": "巴巴多斯", "BD": "孟加拉国", "BE": "比利时", "BF": "布基纳法索", "BG": "保加利亚", "BH": "巴林",
    "BI": "布隆迪", "BJ": "贝宁", "BL": "圣巴泰勒米", "BM": "百慕大", "BN": "文莱", "BO": "玻利维亚",
    "BQ": "荷属加勒比区", "BR": "巴西", "BS": "巴哈马", "BT": "不丹", "BV": "布韦岛", "BW": "博茨瓦纳",
    "BY": "白俄罗斯", "BZ": "伯利兹", "CA": "加拿大", "CC": "科科斯（基林）群岛", "CD": "刚果（金）", "CF": "中非共和国",
    "CG": "刚果（布）", "CH": "瑞士", "CI": "科特迪瓦", "CK": "库克群岛", "CL": "智利", "CM": "喀麦隆",
    "CN": "中国", "CO": "哥伦比亚", "CR": "哥斯达黎加", "CU": "古巴", "CV": "佛得角", "CW": "库拉索",
    "CX": "圣诞岛", "CY": "塞浦路斯", "CZ": "捷克", "DE": "德国", "DJ": "吉布提", "DK": "丹麦",
    "DM": "多米尼克", "DO": "多米尼加共和国", "DZ": "阿尔及利亚", "EC": "厄瓜多尔", "EE": "爱沙尼亚", "EG": "埃及",
    "EH": "西撒哈拉", "ER": "厄立特里亚", "ES": "西班牙", "ET": "埃塞俄比亚", "EU": "欧盟", "FI": "芬兰",
    "FJ": "斐济", "FK": "福克兰群岛", "FM": "密克罗尼西亚", "FO": "法罗群岛", "FR": "法国", "GA": "加蓬",
    "GB": "英国", "GD": "格林纳达", "GE": "格鲁吉亚", "GF": "法属圭亚那", "GG": "根西岛", "GH": "加纳",
    "GI": "直布罗陀", "GL": "格陵兰", "GM": "冈比亚", "GN": "几内亚", "GP": "瓜德罗普", "GQ": "赤道几内亚",
    "GR": "希腊", "GS": "南乔治亚和南桑威奇群岛", "GT": "危地马拉", "GU": "关岛", "GW": "几内亚比绍", "GY": "圭亚那",
    "HK": "香港", "HM": "赫德岛和麦克唐纳群岛", "HN": "洪都拉斯", "HR": "克罗地亚", "HT": "海地", "HU": "匈牙利",
    "ID": "印度尼西亚", "IE": "爱尔兰", "IL": "以色列", "IM": "马恩岛", "IN": "印度", "IO": "英属印度洋领地",
    "IQ": "伊拉克", "IR": "伊朗", "IS": "冰岛", "IT": "意大利", "JE": "泽西岛", "JM": "牙买加",
    "JO": "约旦", "JP": "日本", "KE": "肯尼亚", "KG": "吉尔吉斯斯坦", "KH": "柬埔寨", "KI": "基里巴斯",
    "KM": "科摩罗", "KN": "圣基茨和尼维斯", "KP": "朝鲜", "KR": "韩国", "KW": "科威特", "KY": "开曼群岛",
    "KZ": "哈萨克斯坦", "LA": "老挝", "LB": "黎巴嫩", "LC": "圣卢西亚", "LI": "列支敦士登", "LK": "斯里兰卡",
    "LR": "利比里亚", "LS": "莱索托", "LT": "立陶宛", "LU": "卢森堡", "LV": "拉脱维亚", "LY": "利比亚",
    "MA": "摩洛哥", "MC": "摩纳哥", "MD": "摩尔多瓦", "ME": "黑山", "MF": "法属圣马丁", "MG": "马达加斯加",
    "MH": "马绍尔群岛", "MK": "北马其顿", "ML": "马里", "MM": "缅甸", "MN": "蒙古", "MO": "澳门",
    "MP": "北马里亚纳群岛", "MQ": "马提尼克", "MR": "毛里塔尼亚", "MS": "蒙特塞拉特", "MT": "马耳他", "MU": "毛里求斯",
    "MV": "马尔代夫", "MW": "马拉维", "MX": "墨西哥", "MY": "马来西亚", "MZ": "莫桑比克", "NA": "纳米比亚",
    "NC": "新喀里多尼亚", "NE": "尼日尔", "NF": "诺福克岛", "NG": "尼日利亚", "NI": "尼加拉瓜", "NL": "荷兰",
    "NO": "挪威", "NP": "尼泊尔", "NR": "瑙鲁", "NU": "纽埃", "NZ": "新西兰", "OM": "阿曼",
    "PA": "巴拿马", "PE": "秘鲁", "PF": "法属波利尼西亚", "PG": "巴布亚新几内亚", "PH": "菲律宾", "PK": "巴基斯坦",
    "PL": "波兰", "PM": "圣皮埃尔和密克隆群岛", "PN": "皮特凯恩群岛", "PR": "波多黎各", "PS": "巴勒斯坦", "PT": "葡萄牙",
    "PW": "帕劳", "PY": "巴拉圭", "QA": "卡塔尔", "RE": "留尼汪", "RO": "罗马尼亚", "RS": "塞尔维亚",
    "RU": "俄罗斯", "RW": "卢旺达", "SA": "沙特阿拉伯", "SB": "所罗门群岛", "SC": "塞舌尔", "SD": "苏丹",
    "SE": "瑞典", "SG": "新加坡", "SH": "圣赫勒拿", "SI": "斯洛文尼亚", "SJ": "斯瓦尔巴和扬马延", "SK": "斯洛伐克",
    "SL": "塞拉利昂", "SM": "圣马力诺", "SN": "塞内加尔", "SO": "索马里", "SR": "苏里南", "SS": "南苏丹",
    "ST": "圣多美和普林西比", "SV": "萨尔瓦多", "SX": "荷属圣马丁", "SY": "叙利亚", "SZ": "斯威士兰", "TC": "特克斯和凯科斯群岛",
    "TD": "乍得", "TF": "法属南部领地", "TG": "多哥", "TH": "泰国", "TJ": "塔吉克斯坦", "TK": "托克劳",
    "TL": "东帝汶", "TM": "土库曼斯坦", "TN": "突尼斯", "TO": "汤加", "TR": "土耳其", "TT": "特立尼达和多巴哥",
    "TV": "图瓦卢", "TW": "台湾", "TZ": "坦桑尼亚", "UA": "乌克兰", "UG": "乌干达", "UM": "美国本土外小岛屿",
    "US": "美国", "UY": "乌拉圭", "UZ": "乌兹别克斯坦", "VA": "梵蒂冈", "VC": "圣文森特和格林纳丁斯", "VE": "委内瑞拉",
    "VG": "英属维尔京群岛", "VI": "美属维尔京群岛", "VN": "越南", "VU": "瓦努阿图", "WF": "瓦利斯和富图纳", "WS": "萨摩亚",
    "XK": "科索沃", "YE": "也门", "YT": "马约特", "ZA": "南非", "ZM": "赞比亚", "ZW": "津巴布韦",
}

def country_zh(code: Any = "", name: Any = "") -> str:
    """国家中文名：优先按 ISO 代码映射（覆盖全部国家），再按英文名映射。"""
    code = str(code or "").strip().upper()
    if code in COUNTRY_CODE_ZH:
        return COUNTRY_CODE_ZH[code]
    name = str(name or "").strip()
    return COUNTRY_TRANSLATIONS.get(name, name)


# 地点只显示到市一级：国家·省/州·市。市以下的区/县/郡去掉，
# 行政后缀换成人们熟悉的常用名（东京都→东京、首尔特别市→首尔、
# 广西壮族自治区→广西、上海直辖市→上海、香港特别行政区→香港）。
_PLACE_COMMON = {
    "东京都": "东京", "首尔特别市": "首尔", "广西壮族自治区": "广西",
    "上海直辖市": "上海", "香港特别行政区": "香港", "澳门特别行政区": "澳门",
    "内蒙古自治区": "内蒙古", "新疆维吾尔自治区": "新疆",
    "宁夏回族自治区": "宁夏", "西藏自治区": "西藏",
    "北京直辖市": "北京", "天津直辖市": "天津", "重庆直辖市": "重庆",
    "世宗特别自治市": "世宗", "济州特别自治道": "济州",
    "江原特别自治道": "江原道", "全北特别自治道": "全罗北道",
    "北海道": "北海道",
}
# 本身就是城市级的省/州（直辖市、特别市、都府等）：其下英文地名
# 多为区（如东京都的 Minato、首尔的 Yeongdeungpo-gu），去掉。
_PLACE_MUNICIPALITIES = {
    "东京", "大阪", "京都", "首尔", "釜山", "仁川", "大邱", "大田",
    "光州", "蔚山", "世宗", "济州", "北京", "上海", "天津", "重庆",
    "香港", "澳门", "台北", "新北", "桃园", "台中", "台南", "高雄",
    "tokyo", "osaka", "kyoto", "seoul", "busan", "incheon", "daegu",
    "daejeon", "gwangju", "ulsan", "sejong", "jeju", "beijing",
    "shanghai", "tianjin", "chongqing", "hong kong", "macau", "macao",
    "taipei", "new taipei", "taoyuan", "taichung", "tainan", "kaohsiung",
}
_SUB_CITY_ZH = ("街道", "新区", "区", "县", "郡", "镇", "乡", "村")
_SUB_CITY_EN = re.compile(
    r"(?:-(?:gu|gun|eup|myeon|dong|ri|ku|cho|machi|son|mura)"
    r"|\s+(?:ward|district|county|township|borough))$", re.I)


def _common_place(part: str, country: str = "", region: bool = False) -> str:
    """行政区名换常用名；不误伤正常市名（津市/沙市、兰州/苏州等保留）。"""
    part = part.strip()
    if part in _PLACE_COMMON:
        return _PLACE_COMMON[part]
    # 英文行政后缀（Kansas City 等正常市名不剥 City）
    part = re.sub(r"\s+(?:Special|Metropolitan)\s+City$", "", part, flags=re.I)
    part = re.sub(r"\s+(?:Special Administrative Region|SAR|Prefecture|Province)$",
                  "", part, flags=re.I)
    if not re.search(r"[\u4e00-\u9fff]", part):
        return part
    part = re.sub(r"(?:壮族|回族|维吾尔)?自治区$", "", part)
    part = re.sub(r"(?:[\u4e00-\u9fff]{1,6}族)+自治州$", "", part)
    for suffix in ("特别行政区", "特别自治市", "特别自治道", "直辖市",
                   "特别市", "广域市", "自治市"):
        if part.endswith(suffix) and len(part) > len(suffix):
            part = part[:-len(suffix)]
            break
    if part.endswith("省") and len(part) >= 3:
        part = part[:-1]
    if part.endswith("地区") and len(part) > 4:
        part = part[:-2]
    # 日本都/府/县：东京都→东京、大阪府→大阪、神奈川县→神奈川（北海道保留）
    if region and country in ("日本", "Japan") and len(part) >= 3 \
            and part[-1] in "都府県县" and part != "北海道":
        part = part[:-1]
    if part.endswith("市") and len(part) >= 3:
        part = part[:-1]
    return part


def _is_sub_city(part: str) -> bool:
    part = part.strip()
    if part.endswith("市"):
        return False
    return part.endswith(_SUB_CITY_ZH) or bool(_SUB_CITY_EN.search(part))


def simplify_location(value: Any) -> str:
    """地点简化为最多国家·省/州·市，市以下去掉，存量与新数据都适用。"""
    if isinstance(value, (list, tuple)):
        parts = [str(v).strip() for v in value]
    else:
        parts = [v.strip() for v in str(value or "").split(" · ")]
    parts = [p for p in parts if p]
    while len(parts) > 2 and _is_sub_city(parts[-1]):
        parts.pop()
    parts = parts[:3]
    if not parts:
        return ""
    country = _common_place(parts[0])
    normalized = [country] + [
        _common_place(p, country=parts[0], region=(i == 1))
        for i, p in enumerate(parts[1:], start=1)
    ]
    # 城市级省/州下的未译英文地名是区（如 Minato），去掉；
    # 中文市名（八王子市→八王子、西归浦市→西归浦）保留。
    if len(normalized) == 3 \
            and normalized[1].lower() in _PLACE_MUNICIPALITIES \
            and not re.search(r"[\u4e00-\u9fff]", parts[2]) \
            and not re.search(r"(?:-shi|\sCity)$", parts[2], re.I):
        normalized.pop()
    return " · ".join(dict.fromkeys(p for p in normalized if p))



def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_vpngate_rows(text: str) -> list[dict[str, str]]:
    """解析 VPNGate 的 *vpn_servers + CSV 格式。"""
    lines = text.lstrip("\ufeff").splitlines()
    if lines and lines[0].strip() == "*vpn_servers":
        lines = lines[1:]
    if not lines:
        return []
    reader = csv.DictReader(lines)
    return [dict(row) for row in reader if row.get("#HostName")]


def decode_config(encoded: str) -> str:
    try:
        return base64.b64decode(encoded, validate=True).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return ""


def parse_remote(config_text: str, fallback_ip: str = "") -> tuple[str, int, str]:
    host, port, proto = fallback_ip, 0, "unknown"
    for raw in config_text.splitlines():
        parts = raw.strip().split()
        if not parts or parts[0].startswith(("#", ";")):
            continue
        if parts[0].lower() == "proto" and len(parts) > 1:
            proto = parts[1].lower()
        elif parts[0].lower() == "remote" and len(parts) >= 3:
            host, port = parts[1], safe_int(parts[2])
            if len(parts) > 3:
                proto = parts[3].lower()
            break
    return host, port, proto


def row_to_node(row: dict[str, str], config_text: str) -> dict[str, Any]:
    ip = str(row.get("IP", "")).strip()
    remote_host, remote_port, proto = parse_remote(config_text, ip)
    country_long = str(row.get("CountryLong", "")).strip()
    hostname = str(row.get("#HostName", "")).strip()
    return {
        "id": f"{hostname}_{ip}_{remote_port}_{proto}", "hostname": hostname,
        "ip": ip, "remote_host": remote_host, "remote_port": remote_port, "proto": proto,
        "score": safe_int(row.get("Score")), "ping": safe_int(row.get("Ping")),
        "speed": safe_int(row.get("Speed")), "num_vpn_sessions": safe_int(row.get("NumVpnSessions")),
        "uptime": safe_int(row.get("Uptime")), "total_users": safe_int(row.get("TotalUsers")),
        "total_traffic": safe_int(row.get("TotalTraffic")), "log_type": row.get("LogType", ""),
        "operator": row.get("Operator", ""), "message": row.get("Message", ""),
        "country": country_zh(row.get("CountryShort"), country_long),
        "country_short": str(row.get("CountryShort", "")).strip().upper(),
        "config": config_text, "ip_type": "unknown", "ip_type_reason": "not_checked",
        "ip_type_confidence": "low", "ip_type_sources": [],
        "is_proxy": False, "is_vpn": False, "is_tor": False,
        "is_datacenter": False, "is_mobile": False, "is_hosting": False,
        "risk_score": None, "company_type": "", "abuse_type": "",
        "risk_level": "unknown", "risk_reasons": [],
    }


def _read_snapshot(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace")


class _BoundHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, source_address: str):
        super().__init__()
        self.source_address = source_address

    def http_open(self, request):
        return self.do_open(
            lambda host, **kwargs: http.client.HTTPConnection(
                host, source_address=(self.source_address, 0), **kwargs
            ),
            request,
        )


class _BoundHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, source_address: str):
        self.source_address = source_address
        self.context = ssl.create_default_context()
        super().__init__(context=self.context, check_hostname=True)

    def https_open(self, request):
        return self.do_open(
            lambda host, **kwargs: http.client.HTTPSConnection(
                host, source_address=(self.source_address, 0), **kwargs
            ),
            request,
            context=self.context,
        )


def management_source() -> str | None:
    """Find the VPS uplink address preserved by the management route."""
    return management_route.management_source_address()


def _urlopen(request: urllib.request.Request, timeout: float,
             source_address: str | None = None):
    if not source_address:
        return urllib.request.urlopen(request, timeout=timeout)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _BoundHTTPHandler(source_address),
        _BoundHTTPSHandler(source_address),
    )
    return opener.open(request, timeout=timeout)


def _nodes_from_text(text: str) -> list[dict[str, Any]]:
    nodes = []
    for row in parse_vpngate_rows(text):
        encoded = str(row.get("OpenVPN_ConfigData_Base64", "")).strip()
        decoded = decode_config(encoded)
        node = row_to_node(row, decoded)
        if node["ip"] and decoded:
            nodes.append(node)
    return nodes


def fetch_candidates() -> list[dict[str, Any]]:
    """合并本地 CSV、HTTPS 镜像与 VPNGate API 的全部节点并按 id 去重。

    单个来源只返回约 100 个节点且国家分布偏斜；合并多源能扩大覆盖。
    任一来源失败只跳过该来源，不影响其他来源的结果；后出现的来源
    （镜像、API 通常更新）覆盖同 id 节点的字段。
    """
    sources: list[tuple[str, bool]] = []
    if config.VPNGATE_DATA_DIR.exists():
        sources.extend((str(p), True) for p in sorted(config.VPNGATE_DATA_DIR.glob("*.csv")))
    if config.VPNGATE_MIRROR_HTTPS_URL:
        sources.append((config.VPNGATE_MIRROR_HTTPS_URL, False))
    if config.VPNGATE_API_HTTPS_URL:
        sources.append((config.VPNGATE_API_HTTPS_URL, False))
    source_address = management_source()
    merged: dict[str, dict[str, Any]] = {}
    for source, local in sources:
        try:
            if local:
                text = _read_snapshot(Path(source))
            else:
                request = urllib.request.Request(source, headers={"User-Agent": "ExitWeave/0.1"})
                with _urlopen(request, timeout=20, source_address=source_address) as response:
                    text = response.read(32 * 1024 * 1024).decode("utf-8-sig", errors="replace")
            found = _nodes_from_text(text)
        except (OSError, urllib.error.URLError, TimeoutError, ValueError) as exc:
            logger.warning("节点源不可用 source=%s error=%s: %s", source, type(exc).__name__, exc)
            continue
        if not found:
            logger.warning("节点源返回 0 个有效节点 source=%s", source)
            continue
        for node in found:
            merged[node["id"]] = node
    return list(merged.values())


_CLASSIFICATION_FIELDS = (
    "owner", "asn", "location", "geo_country_short", "ip_type", "ip_type_reason",
    "ip_type_confidence", "is_proxy", "is_vpn", "is_tor", "is_datacenter",
    "is_mobile", "is_hosting", "risk_score", "company_type", "abuse_type",
    "risk_level", "risk_reasons", "ip_type_sources",
)


def _atomic_write_json(path: Path, payload: Any) -> None:
    """原子写 JSON：先写同目录临时文件并 fsync，再 replace 覆盖。

    旧实现直接 write_text，崩溃/断电会留下半份 JSON，重启后节点池
    全清、已删节点全部复活。序列化在动文件之前完成，失败时原文件
    保持完好。
    """
    text = json.dumps(payload, ensure_ascii=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        Path(name).replace(path)
    finally:
        Path(name).unlink(missing_ok=True)
    try:  # 目录项落盘，断电后 rename 本身不丢
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def merge_node_pool(existing: list[dict[str, Any]], found: list[dict[str, Any]],
                    now: float | None = None, ttl: float = NODE_POOL_TTL) -> list[dict[str, Any]]:
    """把本次刷新并入节点池：保留 TTL 内见过的节点，过期丢弃。

    VPNGate 每次只返回约 100 个节点且轮换，累积多轮结果才能覆盖
    美国、英国、法国等低占比国家。刷新到的节点更新字段但保留已有
    分类结果，避免每次刷新都回到 unknown。手动添加的节点不参与
    TTL 过期——刷新永远不会命中它们，按 TTL 删等于 3 天后静默丢失
    用户自己加的节点；只能由用户手动删除。
    """
    now = time.time() if now is None else now
    pool: dict[str, dict[str, Any]] = {}
    for node in existing:
        last_seen = node.get("last_seen")
        if not isinstance(last_seen, (int, float)) or isinstance(last_seen, bool):
            last_seen = now
        if node.get("manual") or now - last_seen <= ttl:
            node["country"] = country_zh(node.get("country_short"), node.get("country"))
            if node.get("location"):
                node["location"] = simplify_location(node["location"])
            node.setdefault("first_seen", last_seen)
            node["last_seen"] = last_seen
            pool[node["id"]] = node
    for node in found:
        previous = pool.get(node["id"])
        if previous is not None:
            for key in _CLASSIFICATION_FIELDS:
                if key in previous:
                    node[key] = previous[key]
            if previous.get("manual"):
                node["manual"] = True
            node["first_seen"] = previous.get("first_seen", now)
        else:
            node.setdefault("first_seen", now)
        node["last_seen"] = now
        pool[node["id"]] = node
    return list(pool.values())

def save_node_pool(pool: list[dict[str, Any]]) -> None:
    with _pool_lock:
        try:
            _atomic_write_json(NODE_POOL_FILE, pool)
        except (OSError, TypeError, ValueError):
            pass

def load_node_pool() -> list[dict[str, Any]]:
    try:
        data = json.loads(NODE_POOL_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    now = time.time()
    pool: list[dict[str, Any]] = []
    for node in data:  # 坏一条只跳过一条，不能清掉全池（含手动节点）
        if not isinstance(node, dict) or not node.get("id"):
            continue
        try:
            last_seen = float(node.get("last_seen") or now)
        except (TypeError, ValueError):
            continue
        if not node.get("manual") and now - last_seen > NODE_POOL_TTL:
            continue
        node["country"] = country_zh(node.get("country_short"), node.get("country"))
        if node.get("location"):
            node["location"] = simplify_location(node["location"])
        pool.append(node)
    return pool

def load_deleted_node_ids() -> set[str]:
    try:
        data = json.loads(DELETED_NODES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, list):
        return set()
    return {x for x in data if isinstance(x, str) and x}

def save_deleted_node_ids(ids: set[str]) -> None:
    with _pool_lock:
        try:
            _atomic_write_json(DELETED_NODES_FILE, sorted(ids))
        except (OSError, TypeError, ValueError):
            pass

def public_ip(value: Any) -> str:
    if not isinstance(value, str) or "%" in value:
        return ""
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return ""
    return str(address) if address.is_global and not address.is_multicast else ""


def classify_ip_type(item: dict[str, Any]) -> tuple[str, str]:
    """识别 API 提供的显式 mobile/hosting 字段。"""
    if item.get("mobile") is True:
        return "mobile", "mobile_flag"
    if item.get("hosting") is True:
        return "hosting", "hosting_flag"
    provider = " ".join(str(item.get(k) or "") for k in ("isp", "org", "as", "asname"))
    if not provider.strip():
        return "unknown", "missing_provider_data"
    if item.get("proxy") is True and _DATACENTER_RE.search(provider):
        return "hosting", "proxy_provider_datacenter"
    return "unknown", "network_type_unconfirmed"


def classification_confidence(reason: str) -> str:
    if reason in {"mobile_flag", "hosting_flag", "secondary_datacenter", "secondary_mobile"}:
        return "high"
    if reason in {"asn_isp", "asn_hosting"}:
        return "medium"
    return "low"


def load_ip_cache() -> dict[str, dict[str, Any]]:
    with _cache_lock:
        try:
            value = json.loads(IP_CACHE_FILE.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}


def save_ip_cache(cache: dict[str, dict[str, Any]]) -> None:
    """原子写缓存，避免进程中断留下半份 JSON。"""
    with _cache_lock:
        try:
            now = time.time()
            clean = {ip: entry for ip, entry in cache.items()
                     if isinstance(entry, dict) and isinstance(entry.get("cached_at"), (int, float))
                     and 0 <= now - entry["cached_at"] < IP_CACHE_TTL}
            _atomic_write_json(IP_CACHE_FILE, clean)
        except (OSError, TypeError, ValueError):
            pass


def provider_json(request: urllib.request.Request, limit: int = 65536) -> Any:
    host = urllib.parse.urlsplit(request.full_url).hostname or ""
    with _provider_lock:
        if _provider_cooldowns.get(host, 0) > time.monotonic():
            return None
    request.add_header("Accept", "application/json")
    request.add_header("User-Agent", "ExitWeave-IP/0.1")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            raw = response.read(limit + 1)
        return json.loads(raw) if len(raw) <= limit else None
    except urllib.error.HTTPError as exc:
        delay = config.IP_QUERY_COOLDOWN
        if exc.code == 403:
            delay = max(delay, 86400)
        elif exc.code >= 500:
            delay = max(delay, 30)
        with _provider_lock:
            _provider_cooldowns[host] = max(_provider_cooldowns.get(host, 0), time.monotonic() + delay)
        return None
    except (OSError, ValueError, TimeoutError):
        return None


def parse_ip_report(ip: str, data: Any, source: str) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("error") or data.get("is_bogon") is True:
        return {}
    reported = public_ip(data.get("ip"))
    if reported != ip:
        return {}
    company_type = abuse_type = ""
    if source == "ipquery.io":
        network = data.get("isp") if isinstance(data.get("isp"), dict) else {}
        owner, asn = network.get("org") or network.get("isp"), network.get("asn")
        risk = data.get("risk")
        location = data.get("location")
    else:
        company, network = data.get("company"), data.get("asn")
        owner = company.get("name") if isinstance(company, dict) else company
        if isinstance(company, dict):
            company_type = str(company.get("type") or "")
        abuser = data.get("abuser")
        if isinstance(abuser, dict):
            abuse_type = str(abuser.get("type") or "")
        asn = network.get("asn") if isinstance(network, dict) else network
        if not owner and isinstance(network, dict):
            owner = network.get("org") or network.get("descr")
        risk, location = data, data.get("location") or data
    risk = risk if isinstance(risk, dict) else {}
    location = location if isinstance(location, dict) else {}
    is_datacenter = risk.get("is_datacenter") is True or company_type.lower() in {
        "hosting", "datacenter", "data_center", "colo", "colocation"}
    is_mobile = risk.get("is_mobile") is True
    if is_mobile and not is_datacenter:
        kind, reason = "mobile", "secondary_mobile"
    elif is_datacenter:
        kind, reason = "hosting", "secondary_datacenter"
    else:
        kind, reason = "unknown", "network_type_unconfirmed"
    place = simplify_location([
        x for x in (location.get("country"),
                    location.get("state") or location.get("region"),
                    location.get("city"))
        if isinstance(x, str) and x])
    owner = owner.strip() if isinstance(owner, str) else ""
    asn = str(asn) if isinstance(asn, (str, int)) and not isinstance(asn, bool) else ""
    score = risk.get("risk_score", risk.get("score"))
    risk_score = float(score) if isinstance(score, (int, float)) and not isinstance(score, bool) else None
    if not (owner or asn or place or kind != "unknown" or risk_score is not None):
        return {}
    return {
        "owner": owner, "asn": asn, "location": place,
        "geo_country_short": str(location.get("country_code") or "").upper(),
        "ip_type": kind, "ip_type_reason": reason,
        "ip_type_confidence": classification_confidence(reason),
        "is_proxy": risk.get("is_proxy") is True,
        "is_vpn": risk.get("is_vpn") is True,
        "is_tor": risk.get("is_tor") is True,
        "is_datacenter": is_datacenter, "is_mobile": is_mobile,
        "is_hosting": kind == "hosting",
        "risk_score": risk_score, "company_type": company_type,
        "abuse_type": abuse_type,
        "ip_type_sources": [source],
    }


def merge_ip_reports(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """交叉核对两个来源：任一来源的机房/移动标记都压过住宅推断。"""
    reports = [r for r in reports if r]
    if not reports:
        return {}
    merged: dict[str, Any] = {}
    for key in ("owner", "asn", "location", "geo_country_short", "company_type", "abuse_type"):
        merged[key] = next((r[key] for r in reports if r.get(key)), "")
    merged["location"] = simplify_location(merged.get("location", ""))
    for key in ("is_proxy", "is_vpn", "is_tor", "is_datacenter", "is_mobile"):
        merged[key] = any(r.get(key) is True for r in reports)
    scores = [r["risk_score"] for r in reports if isinstance(r.get("risk_score"), (int, float))]
    merged["risk_score"] = max(scores) if scores else None
    if merged["is_datacenter"]:
        merged.update(ip_type="hosting", ip_type_reason="secondary_datacenter")
    elif merged["is_mobile"]:
        merged.update(ip_type="mobile", ip_type_reason="secondary_mobile")
    else:
        merged.update(ip_type="unknown", ip_type_reason="network_type_unconfirmed")
    merged["is_hosting"] = merged["ip_type"] == "hosting"
    merged["ip_type_confidence"] = classification_confidence(merged["ip_type_reason"])
    merged["ip_type_sources"] = [src for r in reports for src in r.get("ip_type_sources", [])]
    return merged


def zh_locations(ips: list[str]) -> dict[str, str]:
    """ip-api.com 批量中文地点（lang=zh-CN，每批≤100，免费限15次/分钟）。

    现有 ipquery.io / ipapi.is 无语言参数，只返回英文地名；中文地点
    以此为准。请求失败返回空 dict，调用方保留英文并标记待重试。
    免费端点仅 HTTP、非商业用途。
    """
    result: dict[str, str] = {}
    for start in range(0, len(ips), 100):
        chunk = ips[start:start + 100]
        url = ("http://ip-api.com/batch?lang=zh-CN"
               "&fields=status,country,countryCode,regionName,city,query")
        request = urllib.request.Request(
            url, data=json.dumps(chunk).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        data = provider_json(request, 512 * 1024)
        if not isinstance(data, list):
            continue
        for item in data:
            if not isinstance(item, dict) or item.get("status") != "success":
                continue
            ip = public_ip(item.get("query"))
            place = simplify_location([
                x for x in (country_zh(item.get("countryCode"), item.get("country")),
                            item.get("regionName"), item.get("city"))
                if isinstance(x, str) and x.strip()])
            if ip and place:
                result[ip] = place
    return result


def query_public_ip(ip: str) -> dict[str, Any]:
    reports = []
    for source, url in (
        ("ipquery.io", f"https://api.ipquery.io/{ip}?format=json"),
        ("ipapi.is", f"https://api.ipapi.is/?q={ip}"),
    ):
        reports.append(parse_ip_report(ip, provider_json(urllib.request.Request(url)), source))
    return merge_ip_reports(reports)


def compute_risk(node: dict[str, Any]) -> tuple[str, list[str]]:
    """综合 IP 信誉信号与 VPNGate 使用人数给出风险等级。

    家宽标签不等于安全：被大量人共用、被标记为代理/Tor 或风险分
    高的住宅节点同样不适合使用。
    """
    points = 0
    reasons: list[str] = []
    if node.get("is_tor"):
        points += 50; reasons.append("tor_exit")
    if node.get("is_proxy"):
        points += 30; reasons.append("proxy_flag")
    if node.get("is_vpn"):
        points += 15; reasons.append("vpn_flag")
    if node.get("is_datacenter") or node.get("ip_type") == "hosting":
        points += 40; reasons.append("datacenter")
    score = node.get("risk_score")
    if isinstance(score, (int, float)):
        if score >= 75:
            points += 50; reasons.append("risk_score_high")
        elif score >= 40:
            points += 25; reasons.append("risk_score_medium")
    if str(node.get("company_type") or "").lower() in {"hosting", "datacenter"}:
        points += 20; reasons.append("hosting_company")
    sessions = safe_int(node.get("num_vpn_sessions"))
    if sessions >= 30:
        points += 35; reasons.append("many_sessions")
    elif sessions >= 10:
        points += 15; reasons.append("busy_sessions")
    users = safe_int(node.get("total_users"))
    if users >= 10000:
        points += 15; reasons.append("many_total_users")
    elif users >= 1000:
        points += 5; reasons.append("popular_node")
    if points >= 50:
        return "high", reasons
    if points >= 20:
        return "medium", reasons
    if node.get("ip_type") in (None, "unknown") and not reasons and score is None:
        return "unknown", reasons
    return "low", reasons


def asn_category(value: Any) -> str:
    match = re.match(r"^(?:AS)?(\d{1,10})(?:\s|$)", str(value or ""), re.I)
    if not match or not 0 < int(match[1]) <= 4294967295:
        return ""
    number = match[1]
    with _cache_lock:
        cached = _asn_cache.get(number)
        if cached and cached[1] > time.monotonic():
            return cached[0]
    url = f"https://raw.githubusercontent.com/ipverse/as-ip-blocks/master/as/{number}/aggregated.json"
    data = provider_json(urllib.request.Request(url), 512 * 1024)
    valid = isinstance(data, dict) and str(data.get("asn")) == number and isinstance(data.get("metadata"), dict)
    category = str(data["metadata"].get("category") or "unclassified") if valid else ""
    with _cache_lock:
        # 负缓存 1 小时：查不到的 ASN 不要每轮刷新都重拉 GitHub
        _asn_cache[number] = (category, time.monotonic() + (config.ASN_CACHE_TTL if valid else FAILED_RETRY_TTL))
        if len(_asn_cache) > 2048:  # bound growth over long uptime
            now = time.monotonic()
            for key in [k for k, (_, exp) in _asn_cache.items() if exp <= now]:
                del _asn_cache[key]
            while len(_asn_cache) > 2048:
                del _asn_cache[next(iter(_asn_cache))]
    return category


def apply_ip_cache_entry(node: dict[str, Any], entry: dict[str, Any]) -> None:
    for key in ("owner", "asn", "location", "geo_country_short", "ip_type", "ip_type_reason",
                "ip_type_confidence", "is_proxy", "is_vpn", "is_tor", "is_datacenter",
                "is_mobile", "is_hosting", "risk_score", "company_type", "abuse_type",
                "ip_type_sources"):
        if key in entry:
            node[key] = simplify_location(entry[key]) if key == "location" else entry[key]


def _entry_ttl(entry: dict[str, Any]) -> float:
    retry = entry.get("retry_ttl")
    if isinstance(retry, (int, float)) and not isinstance(retry, bool) and retry > 0:
        return float(retry)
    if entry.get("retry_lookup"):  # 旧格式缓存：5 分钟后重查一次即迁移新格式
        return 300.0
    return float(IP_CACHE_TTL)


def enrich_ip_info(nodes: list[dict[str, Any]]) -> None:
    """分类单飞：刷新、手加节点、单节点分类可能同时触发，串行执行，
    后到的一轮直接命中前一轮刚落盘的缓存，不重复打供应商。"""
    with _enrich_lock:
        _enrich_ip_info_locked(nodes)


def _enrich_ip_info_locked(nodes: list[dict[str, Any]]) -> None:
    """并发查询不同出口 IP，去重并使用持久化缓存（含负缓存）。"""
    cache = load_ip_cache()
    now = time.time()
    pending: list[str] = []
    zh_pending: list[str] = []
    by_ip: dict[str, list[dict[str, Any]]] = {}
    for node in nodes:
        ip = public_ip(node.get("ip") or node.get("remote_host"))
        if not ip:
            node.setdefault("ip_type", "unknown")
            node.setdefault("ip_type_reason", "invalid_or_nonpublic_ip")
            continue
        by_ip.setdefault(ip, []).append(node)
        entry = cache.get(ip)
        if isinstance(entry, dict) and entry.get("classification_version") == CLASSIFICATION_VERSION:
            cached_at = entry.get("cached_at")
            age = now - cached_at if isinstance(cached_at, (int, float)) else -1
            if 0 <= age < _entry_ttl(entry):
                if not entry.get("negative"):
                    for target in by_ip[ip]:
                        apply_ip_cache_entry(target, entry)
                # 只缺中文地点：单独重试地点批量接口，不重查两个供应商
                checked = entry.get("zh_checked_at")
                if (entry.get("zh_missing") and ip not in zh_pending
                        and (not isinstance(checked, (int, float))
                             or now - checked >= ZH_RETRY_INTERVAL)):
                    zh_pending.append(ip)
                continue
        if ip not in pending:
            pending.append(ip)
    if pending or zh_pending:
        reports: dict[str, dict[str, Any]] = {}
        if pending:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
                reports = dict(zip(pending, pool.map(query_public_ip, pending)))
        zh_targets = [ip for ip, report in reports.items() if report] + zh_pending
        zh = zh_locations(zh_targets) if zh_targets else {}
        for ip in zh_pending:
            entry = cache[ip]
            entry["zh_checked_at"] = now
            if zh.get(ip):
                entry["location"] = zh[ip]
                entry["zh_missing"] = False
                for node in by_ip[ip]:
                    apply_ip_cache_entry(node, entry)
        for ip, report in reports.items():
            if report:
                if zh.get(ip):
                    report["location"] = zh[ip]
                entry = {**report, "classification_version": CLASSIFICATION_VERSION,
                         "cached_at": now, "zh_missing": ip not in zh,
                         "zh_checked_at": now}
                if report.get("ip_type") == "unknown":
                    # 类型未知负缓存 12 小时，不再每轮刷新重查
                    entry["retry_ttl"] = UNKNOWN_RETRY_TTL
                cache[ip] = entry
                for node in by_ip[ip]:
                    apply_ip_cache_entry(node, entry)
            else:
                previous = cache.get(ip)
                if (isinstance(previous, dict) and not previous.get("negative")
                        and previous.get("classification_version") == CLASSIFICATION_VERSION):
                    # 供应商暂时全挂：保留旧分类，1 小时后再试，不清成未知
                    entry = {**previous, "cached_at": now,
                             "retry_ttl": FAILED_RETRY_TTL}
                    entry.pop("retry_lookup", None)
                    cache[ip] = entry
                    for node in by_ip[ip]:
                        apply_ip_cache_entry(node, entry)
                else:
                    # 负缓存：失败结果也落盘，1 小时内不再重查
                    cache[ip] = {"classification_version": CLASSIFICATION_VERSION,
                                 "cached_at": now, "negative": True,
                                 "retry_ttl": FAILED_RETRY_TTL}
        save_ip_cache(cache)
    # 住宅判定收紧：需要 ISP 类别证据，且无机房/移动/代理/Tor 标记。
    # is_vpn 不排除——VPNGate 节点本身就是 VPN 服务器，该标记只计风险。
    # ASN 类别按不同 ASN 并发预取，避免 unknown 节点逐个串行拉 GitHub。
    unknown_asns = sorted({str(node["asn"]) for node in nodes
                           if node.get("ip_type") == "unknown" and node.get("asn")})
    asn_categories: dict[str, str] = {}
    if unknown_asns:
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(4, len(unknown_asns))) as pool:
            asn_categories = dict(zip(unknown_asns, pool.map(asn_category, unknown_asns)))
    for node in nodes:
        if node.get("ip_type") == "unknown":
            category = asn_categories.get(str(node.get("asn") or ""), "")
            company_isp = str(node.get("company_type") or "").lower() == "isp"
            flagged = any(node.get(k) for k in ("is_datacenter", "is_mobile", "is_proxy", "is_tor"))
            if category == "hosting":
                node.update(ip_type="hosting", ip_type_reason="asn_hosting", ip_type_confidence="medium", is_hosting=True)
                node.setdefault("ip_type_sources", []).append("ipverse/as-ip-blocks")
            elif (category == "isp" or company_isp) and not flagged:
                node.update(ip_type="residential", ip_type_reason="asn_isp", ip_type_confidence="medium")
                if category == "isp":
                    node.setdefault("ip_type_sources", []).append("ipverse/as-ip-blocks")
            elif (category == "isp" or company_isp) and flagged:
                node["ip_type_reason"] = "isp_but_flagged"
        node["risk_level"], node["risk_reasons"] = compute_risk(node)


def filter_candidates(nodes: list[dict[str, Any]], residential_only: bool | None = None) -> list[dict[str, Any]]:
    """住宅筛选只影响候选连接集合，节点原始类型仍保留给面板展示。"""
    enabled = config.RESIDENTIAL_ONLY if residential_only is None else residential_only
    if not enabled:
        return list(nodes)
    return [node for node in nodes
            if node.get("ip_type") == "residential" and node.get("risk_level") != "high"]
