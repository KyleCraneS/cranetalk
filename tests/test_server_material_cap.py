"""服务器执行者的素材每小时上限封顶 10：线上已有的抖音执行者行建时是 60，不改库也只读 10 个。电脑小助手不受影响。"""
from types import SimpleNamespace

from sph_reply.blogger_service import SERVER_MATERIAL_MAX, BloggerService


def _svc():
    fake = SimpleNamespace(cfg={})
    fake._helper_hourly = lambda h, k, d: BloggerService._helper_hourly(fake, h, k, d)
    return fake


def per_hour(helper):
    return BloggerService._material_per_hour(_svc(), helper)


def test_server_executor_material_capped_at_10():
    assert SERVER_MATERIAL_MAX == 10
    assert per_hour({"exec_kind": "server_douyin", "material_per_hour": 60}) == 10
    assert per_hour({"exec_kind": "server_bilibili", "material_per_hour": 5}) == 5
    assert per_hour({"exec_kind": "server_douyin", "material_per_hour": 0}) == 0


def test_wechat_helper_not_capped():
    assert per_hour({"exec_kind": "wechat_pc", "material_per_hour": 60}) == 60
    assert per_hour({"material_per_hour": 60}) == 60
    assert per_hour(None) == 60
