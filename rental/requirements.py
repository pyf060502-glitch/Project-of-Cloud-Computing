"""教学版中文入口，只识别明确的工作地、支出上限、单程通勤和套数。"""

import re
from decimal import Decimal
from unicodedata import normalize


_CAP = r"(?:不能超过|不得超过|不超过|不超|不高于|最多|至多|上限|控制在|≤|<=)?(?:为|是|:)?"
_DIGITS = str.maketrans("一二两三四五六七八九", "1223456789")
_MONEY = r"([0-9]{1,8}(?:[.][0-9]{1,4}万|万)?|[一二两三四五六七八九]万)元?(?:以内|以下|之内)?"
_FIELDS = {
    "destination": r"(?:工作地(?:点)?(?:是|为|:)?|通勤到)?(?:北京)?(中关村|望京)(?:附近|上班|工作)?",
    "monthly": r"(?:每个?)?月(?:总(?:预算|支出|费用|花费|开支|成本)?|合计|总计|支出|开支)"
               + _CAP + _MONEY,
    "upfront": r"签约时?(?:预算|现金|支出|费用)?" + _CAP + r"(?:能拿出?)?" + _MONEY,
    "commute": r"(?:单程通勤|通勤单程|通勤|单程)(?:时间)?" + _CAP + r"([0-9]{1,4})分钟(?:以内|以下|之内)?",
    "count": r"([一二两三四五六七八九]|[0-9]{1,3})套",
}
_RULES = {key: re.compile(pattern) for key, pattern in _FIELDS.items()}
_FILLER = re.compile(r"[,。、;!?]|[.](?![0-9])|你好|请|帮我|给我|我的|我|希望|想要|想|需要|在|找|推荐|租房子?|租|的|房子|房源|住房")
_LABEL = dict(destination="工作地", monthly="月总支出", upfront="签约支出", commute="通勤时长", count="套数")


def normalized_text(text: str) -> str:
    """匹配时统一全半角、空白与千分位。会话另存用户原文。"""
    source = re.sub(r"\s+", "", normalize("NFKC", text))
    return re.sub(r"(?<=[0-9]),(?=[0-9]{3}(?![0-9]))", "", source)


def field_rule(name: str) -> re.Pattern:
    """提供单条条件的匹配规则，允许宿主只核对管家提议的值。"""
    return _RULES[name]


def quantity(raw: str) -> int:
    number = raw.translate(_DIGITS)
    return int(Decimal(number[:-1]) * 10000) if number.endswith("万") else int(number)


def parse_query(text: str) -> dict:
    """缺省字段留给调用方。未识别的词可能是硬条件，不能跳过。"""
    source = normalized_text(text)
    if "月租" in source or "房租" in source:
        raise ValueError("月租与月总支出不同，请明确包含水电和通勤的每月总支出上限。")
    result = {}
    while source:
        filler = _FILLER.match(source)
        if filler:
            source = source[filler.end():]
            continue
        for key, pattern in _RULES.items():
            match = pattern.match(source)
            if not match:
                continue
            value = match[1]
            if key != "destination":
                value = quantity(value)
                if key == "count" and not value:
                    raise ValueError("找房套数必须大于零。")
            if key in result and result[key] != value:
                raise ValueError(f"{_LABEL[key]}有冲突，请只保留一个值。")
            result[key] = value
            source = source[match.end():]
            break
        else:
            raise ValueError("需求含未支持或不明确的条件。目前仅支持中关村或望京、月总支出、签约支出、单程通勤和套数。")
    return result
