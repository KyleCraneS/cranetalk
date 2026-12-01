import pytest

from sph_reply import config


@pytest.fixture(autouse=True)
def _demo_data_wants_seven_day_window(request, monkeypatch):
    """线上默认已改成不限评论天数（0），但演示数据里有一条更早的评论，很多旧测试靠它被「超过 7 天」忽略。
    这些测试照旧按 7 天跑；要测真正默认值的用 @pytest.mark.real_defaults。"""
    if request.node.get_closest_marker("real_defaults") is None:
        monkeypatch.setitem(config.DEFAULTS["sync"], "max_comment_age_days", 7)


@pytest.fixture(autouse=True)
def _no_fresh_check(request, monkeypatch):
    """内容兜底（太短、和这个号最近的太像就重写）：很多旧测试的假 AI 每条视频都写同一句，测的是别的功能。
    标了 @pytest.mark.no_fresh_check 的测试关掉这一关；内容兜底本身在 test_generator_fresh.py、test_blogger_fresh_service.py 测。"""
    if request.node.get_closest_marker("no_fresh_check") is not None:
        from sph_reply import generator
        monkeypatch.setattr(generator, "_fresh_problem", lambda text, recent: ("", ""))
