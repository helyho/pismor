"""同主题重复表述判定：只比词面，不调模型。"""
from pismor.pipeline.similarity import is_same_fact, normalize_text, similarity


def test_normalize_ignores_width_case_space_and_punctuation():
    assert normalize_text("不要用 EMOJI！") == normalize_text("不要用emoji")


def test_identical_text_is_one():
    assert similarity("不要在回答里用 emoji", "不要在回答里用 emoji") == 1.0


def test_reordered_text_is_still_similar():
    assert is_same_fact("不要用 emoji", "emoji 不要用")


def test_different_constraints_are_not_same():
    assert not is_same_fact("不要用 emoji", "别用 Excel 公式")


def test_empty_text_is_zero():
    assert similarity("", "不要用 emoji") == 0.0
    assert similarity(None, None) == 0.0


def test_one_character_difference_stays_above_threshold():
    assert is_same_fact("不要在回答里用 emoji", "不要在回答中用 emoji")
