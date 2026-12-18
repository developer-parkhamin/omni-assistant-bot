from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Optional

from app.adapters.base import UnifiedMessage, UnifiedReply
from app.config import get_settings

logger = logging.getLogger(__name__)


class BasePlugin(ABC):
    """Base interface for all 50 modular plugins."""

    plugin_id: str  # Must match key in config/plugins.yaml (e.g. f01_multi_currency_fx)
    feature_number: int  # 1..50
    category: str
    title: str
    commands: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return get_settings().is_plugin_enabled(self.plugin_id)

    @property
    def config(self) -> dict:
        return get_settings().get_plugin_cfg(self.plugin_id)

    def matches(self, msg: UnifiedMessage) -> bool:
        text = (msg.text or "").strip()
        if not text:
            return False
        cmd = text.split()[0].lower()
        return cmd in self.commands

    @abstractmethod
    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        """Execute plugin action for the incoming UnifiedMessage."""


class PluginRegistry:
    def __init__(self) -> None:
        self._plugins: dict[str, BasePlugin] = {}

    def register(self, plugin: BasePlugin) -> None:
        self._plugins[plugin.plugin_id] = plugin

    def all_plugins(self) -> list[BasePlugin]:
        return sorted(self._plugins.values(), key=lambda p: p.feature_number)

    def enabled_plugins(self) -> list[BasePlugin]:
        return [p for p in self.all_plugins() if p.enabled]

    def get(self, plugin_id: str) -> Optional[BasePlugin]:
        return self._plugins.get(plugin_id)

    async def dispatch_command(self, msg: UnifiedMessage) -> Optional[UnifiedReply]:
        for plugin in self.enabled_plugins():
            if plugin.matches(msg):
                logger.info("Dispatching to plugin %s (#%d)", plugin.plugin_id, plugin.feature_number)
                return await plugin.handle(msg)
        return None


registry = PluginRegistry()


def register_all_plugins() -> PluginRegistry:
    from app.plugins.communication import register_communication_plugins
    from app.plugins.finance import register_finance_plugins
    from app.plugins.lifestyle import register_lifestyle_plugins
    from app.plugins.monitoring import register_monitoring_plugins
    from app.plugins.productivity import register_productivity_plugins

    register_finance_plugins(registry)
    register_communication_plugins(registry)
    register_productivity_plugins(registry)
    register_monitoring_plugins(registry)
    register_lifestyle_plugins(registry)
    return registry
