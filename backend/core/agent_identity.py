"""
智能体身份工具 - 身份证号生成、随机中/英文姓名生成

身份证号：18 位数字字符串，全局唯一，作为智能体的唯一标识（不可重复）。
姓名：随机中文或英文姓名，自动生成一般不重复，但允许用户改成重复的。
"""

import random
import time


# ─── 中文姓名素材 ──────────────────────────────────────
_ZH_SURNAMES = [
    "李", "王", "张", "刘", "陈", "杨", "赵", "黄", "周", "吴",
    "徐", "孙", "胡", "朱", "高", "林", "何", "郭", "马", "罗",
    "梁", "宋", "郑", "谢", "韩", "唐", "冯", "于", "董", "萧",
    "程", "曹", "袁", "邓", "许", "傅", "沈", "曾", "彭", "吕",
]

_ZH_GIVEN_CHARS = [
    "伟", "芳", "娜", "秀", "敏", "静", "丽", "强", "磊", "军",
    "洋", "勇", "艳", "杰", "娟", "涛", "明", "超", "秀", "霞",
    "平", "刚", "桂", "英", "华", "慧", "俊", "峰", "帆", "宇",
    "晨", "浩", "睿", "轩", "泽", "博", "文", "然", "辰", "熙",
    "梓", "子", "欣", "怡", "涵", "梦", "雨", "思", "嘉", "远",
]

# ─── 英文姓名素材 ──────────────────────────────────────
_EN_FIRST_NAMES = [
    "Alex", "Blake", "Casey", "Dana", "Ellis", "Finley", "Gray", "Harper",
    "Indie", "Jordan", "Kai", "Logan", "Morgan", "Noel", "Oakley", "Parker",
    "Quinn", "Riley", "Sage", "Tatum", "Val", "Wren", "Xen", "Yael", "Zane",
    "Aria", "Beckett", "Cora", "Devon", "Emery", "Flynn", "Gale", "Hollis",
]

_EN_LAST_NAMES = [
    "Reed", "Stone", "Vance", "Wells", "Cross", "Frost", "Hale", "Kerr",
    "Lane", "Mercer", "Nash", "Orion", "Payne", "Quill", "Rhodes", "Slate",
    "Thorne", "Vaughn", "Ward", "Yates", "Zephyr", "Ash", "Blaire", "Chase",
]


# 进程内序列号状态：保证同一毫秒内生成的身份证号也不碰撞
# （asyncio 单线程模型下，本函数内无 await，不会被打断，无需加锁）
_last_ts = 0
_seq = 0


def generate_id_card() -> str:
    """
    生成 18 位数字身份证号。

    结构：13 位毫秒时间戳 + 5 位序列号。
    同一毫秒内序列号单调递增（进程内无碰撞）；跨毫秒时以随机值起始，
    避免跨重启的可预测性。调用方仍应在写库前校验唯一性（PK 约束兜底）。
    """
    global _last_ts, _seq
    ts = int(time.time() * 1000)  # 13 位毫秒时间戳
    if ts == _last_ts:
        _seq = (_seq + 1) % 100000
    else:
        _last_ts = ts
        _seq = random.randint(0, 99999)
    return f"{ts:013d}{_seq:05d}"


def generate_name(lang: str = None) -> tuple[str, str]:
    """
    生成随机姓名。

    Args:
        lang: "zh" / "en"，None 时随机选择语言

    Returns:
        (姓名, 语言) 元组
    """
    if lang is None:
        lang = random.choice(["zh", "en"])

    if lang == "zh":
        surname = random.choice(_ZH_SURNAMES)
        # 名字 1~2 个字
        given_len = random.choice([1, 2])
        given = "".join(random.sample(_ZH_GIVEN_CHARS, given_len))
        return f"{surname}{given}", "zh"
    else:
        first = random.choice(_EN_FIRST_NAMES)
        last = random.choice(_EN_LAST_NAMES)
        return f"{first} {last}", "en"


# 头像候选（emoji），随机分配
_AVATARS = [
    "🤖", "👨‍💻", "👩‍💻", "🧑‍🔬", "🧑‍🎨", "🕵️", "🧙", "🦾",
    "👨‍🏫", "👩‍🏫", "🧑‍💼", "👨‍🔧", "👩‍🔧", "🧑‍🚀", "🦉", "🐧",
]


def random_avatar() -> str:
    """随机挑一个 emoji 头像"""
    return random.choice(_AVATARS)
