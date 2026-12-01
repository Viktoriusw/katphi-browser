"""Los plugins oficiales gratuitos deben tener acceso completo (no 'Sin licencia')."""
from unittest.mock import MagicMock

from plugin_policy import FREE_PLUGIN_IDS
from unified_plugin_manager import UnifiedPluginManager, PluginAccessLevel


def _manager():
    m = UnifiedPluginManager.__new__(UnifiedPluginManager)
    m.plugin_configs_data = {}
    m.auth_manager = None
    m.access_granted = MagicMock()
    m.access_denied = MagicMock()
    return m


def test_free_plugins_get_full_access():
    m = _manager()
    for pid in ("ai_live_ide", "scraping", "proxy", "seo_analyzer"):
        assert pid in FREE_PLUGIN_IDS
        info = m.get_plugin_access(pid)
        assert info.access_level == PluginAccessLevel.PREMIUM
        assert info.is_licensed
        assert m.can_access_feature(pid, "cualquier_funcion")


def test_unknown_plugin_still_denied():
    m = _manager()
    info = m.get_plugin_access("plugin_de_pago_inventado")
    assert info.access_level == PluginAccessLevel.NONE
    assert not m.can_access_feature("plugin_de_pago_inventado", "x")
