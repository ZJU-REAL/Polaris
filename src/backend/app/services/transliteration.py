"""外文书目里的中文标题被音译成了拼音（「dan bai zhi jie gou fen xi …」）：认出来。

这种记录读不懂、也查不到原文，不能当证据：研究方案的外部文献在进清单前去掉它们
（agents/voyage/actions_proposal.py），读取想法时也不再把老数据里的这种外部依据
列出来（schemas/idea.py）。
"""

from __future__ import annotations

import re
import unicodedata

#: 一个汉语拼音音节（不带声调）。
_PINYIN_SYLLABLE_RE = re.compile(
    r"^(?:zh|ch|sh|[bpmfdtnlgkhjqxrzcsyw])?"
    r"(?:iang|iong|uang|ueng|ang|eng|ing|ong|ian|iao|uai|uan|ai|ei|ao|ou|an|en|er|in|un|"
    r"ia|ie|iu|ua|uo|ue|ui|a|o|e|i|u|v)$"
)


def looks_transliterated(title: str) -> bool:
    """标题是不是一串拼音（中文标题被书目库音译成了拉丁字母）。

    实测一份真实方案的外部文献只有一条，标题是「dan bai zhi jie gou fen xi zhi bei jian
    ding yu wei liang ce xu」——一份 2000 年生物多样性馆藏的中文旧文，书目库只给了
    拼音。它读不懂、也查不到原文，不能当证据。四个词以上、八成以上是拼音音节才算：
    英文标题里碰巧是拼音的词（long、men、he）凑不到这个比例。
    """
    # 带声调的写法（dàn bái zhì，书目库里常见）先去掉声调符号；ü 记作 v
    plain = unicodedata.normalize("NFKD", title.replace("ü", "v").replace("Ü", "V"))
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
    words = re.findall(r"[A-Za-z]+", plain)
    if len(words) < 4:
        return False
    pinyin = sum(1 for w in words if _PINYIN_SYLLABLE_RE.match(w.lower()))
    return pinyin >= 0.8 * len(words)
