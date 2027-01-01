"""Configurable eligibility for paid writes; never enables Session or grants access."""
import json

from core.config import get_settings

# Explicit means "eligible for the protocol's checks", never "always write".
_ELIGIBLE = {
    'dashscope:qwen3.8-flash',
    'kie:claude-sonnet-5-6',
    'kie:claude-haiku-5-5',
}
_MODES = {'disabled', 'auto', 'explicit'}


def _unique_modes(pairs):
    modes = {}
    for key, value in pairs:
        if key in modes or key not in _ELIGIBLE or value not in _MODES:
            raise ValueError('Invalid model cache override')
        modes[key] = value
    return modes


def allow_paid_write(provider, model):
    """No malformed configuration can opt a provider into additional costs."""
    if not isinstance(provider, str) or not isinstance(model, str):
        return False
    key = f'{provider}:{model}'
    if key not in _ELIGIBLE:
        return False
    try:
        settings = get_settings()
        if settings.llm_cache_writes_enabled is not True:
            return False
        default = getattr(settings, f'{provider}_cache_mode')
        if default not in _MODES:
            return False
        modes = json.loads(settings.llm_cache_model_modes, object_pairs_hook=_unique_modes)
        return isinstance(modes, dict) and modes.get(key, default) == 'explicit'
    except Exception:
        # Ordinary generation must survive a broken optional cache configuration.
        return False
