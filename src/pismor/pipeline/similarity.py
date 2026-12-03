"""同主题内的重复表述判定。

多值主题（multi=true）允许同一 (维度, 主题) 存多条独立记忆，但用户换标点、
换大小写、调语序重复同一句时不能堆出新行。这里只用词面相似度，不调模型：
归一化后取「序列比值」与「字符二元组 Jaccard」的较大值，阈值默认 0.8。
"""
import re
import unicodedata
from difflib import SequenceMatcher

DEFAULT_SIMILARITY = 0.8


def normalize_text(text: str | None) -> str:
    """全角转半角、统一小写、去掉空白与标点，只留下可比较的字符。"""
    if not text:
        return ""
    value = unicodedata.normalize("NFKC", str(text)).lower()
    return re.sub(r"[\W_]+", "", value)


def _bigrams(value: str) -> set[str]:
    if len(value) < 2:
        return {value} if value else set()
    return {value[i:i + 2] for i in range(len(value) - 1)}


def similarity(a: str | None, b: str | None) -> float:
    """0 到 1 的相似度；相同文本恒为 1，空文本为 0。"""
    left, right = normalize_text(a), normalize_text(b)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    sequence = SequenceMatcher(None, left, right).ratio()
    left_grams, right_grams = _bigrams(left), _bigrams(right)
    shared = left_grams & right_grams
    if shared and min(len(left_grams), len(right_grams)) >= 4:
        # 短句调语序时 Jaccard 会被并集稀释；用较小集合的覆盖率衡量包含关系。
        overlap = len(shared) / min(len(left_grams), len(right_grams))
    else:
        union = left_grams | right_grams
        overlap = len(shared) / len(union) if union else 0.0
    return max(sequence, overlap)


def is_same_fact(a: str | None, b: str | None,
                 threshold: float = DEFAULT_SIMILARITY) -> bool:
    """相似度达到阈值即视为同一句话的重复表述。"""
    return similarity(a, b) >= threshold
