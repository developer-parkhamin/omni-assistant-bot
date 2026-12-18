from app.adapters.kakao_adapter import KakaoAdapter
from app.adapters.base import UnifiedReply
from app.config import get_settings
from app.plugins.base import register_all_plugins


def test_50_plugins_registered():
    reg = register_all_plugins()
    plugins = reg.all_plugins()
    assert len(plugins) == 50
    nums = [p.feature_number for p in plugins]
    assert nums == list(range(1, 51))


def test_plugins_yaml_matches_all_50():
    settings = get_settings()
    reg = register_all_plugins()
    for p in reg.all_plugins():
        assert p.plugin_id in settings.plugins_config


def test_kakao_adapter_roundtrip():
    adapter = KakaoAdapter()
    msg = adapter.parse_skill_request(
        {"userRequest": {"user": {"id": "u123"}, "utterance": "/status"}}
    )
    assert msg.platform == "kakao"
    assert msg.user_id == "u123"
    assert msg.text == "/status"
    resp = adapter.format_skill_response(UnifiedReply(text="OK"))
    assert resp["version"] == "2.0"
    assert resp["template"]["outputs"][0]["simpleText"]["text"] == "OK"
