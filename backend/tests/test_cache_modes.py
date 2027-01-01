"""No mode may create a new paid capability or override the global stop."""
import pytest

from core.config import get_settings
from services import cache_modes


@pytest.mark.parametrize('provider,model', [('kie', 'claude-haiku-5-5'),
                                             ('kie', 'claude-sonnet-5-6'),
                                             ('dashscope', 'qwen3.8-flash')])
def test_guarded_modes(monkeypatch, provider, model):
    settings = get_settings()
    monkeypatch.setattr(settings, 'llm_cache_writes_enabled', True)
    monkeypatch.setattr(settings, 'llm_cache_model_modes', '{}')
    for default in ('disabled', 'auto', 'explicit'):
        monkeypatch.setattr(settings, provider + '_cache_mode', default)
        assert cache_modes.allow_paid_write(provider, model) == (default == 'explicit')
        for mode in ('disabled', 'auto', 'explicit'):
            monkeypatch.setattr(settings, 'llm_cache_model_modes', '{"%s:%s":"%s"}' % (provider, model, mode))
            assert cache_modes.allow_paid_write(provider, model) == (mode == 'explicit')
        monkeypatch.setattr(settings, 'llm_cache_model_modes', '{}')
    monkeypatch.setattr(settings, 'llm_cache_writes_enabled', False)
    assert not cache_modes.allow_paid_write(provider, model)


@pytest.mark.parametrize('config', ['bad', '[]', 'null', '{"kie:claude-sonnet-5-6":"typo"}',
                                     '{"kie:claude-sonnet-5-6":"auto","kie:claude-sonnet-5-6":"explicit"}',
                                     '{"typo:bad":"explicit"}'])
def test_invalid_config_denies_paid_writes(monkeypatch, config):
    monkeypatch.setattr(get_settings(), 'llm_cache_model_modes', config)
    assert not cache_modes.allow_paid_write('kie', 'claude-sonnet-5-6')


def test_unknown_and_unavailable_settings(monkeypatch):
    for p, m in [('kie', 'gpt-6-1-terra'), ('kie', 'gemini-4-hydrogen'), ('kie', 'unknown'),
                 ('dashscope', 'kimi-k3'), ('dashscope', 'qwen4-max'), ('other', 'qwen3.8-flash')]:
        assert not cache_modes.allow_paid_write(p, m)
    monkeypatch.setattr(cache_modes, 'get_settings', lambda: 1 / 0)
    assert not cache_modes.allow_paid_write('kie', 'claude-haiku-5-5')


@pytest.mark.parametrize('value,enabled', [('true', True), ('false', False), ('invalid', False)])
def test_global_switch_fails_closed(value, enabled):
    from core.config import Settings

    settings = Settings(_env_file=None, database_url='postgresql://localhost:1/unused',
                        jwt_secret_key='isolated-test-key', llm_cache_writes_enabled=value)
    assert settings.llm_cache_writes_enabled is enabled
