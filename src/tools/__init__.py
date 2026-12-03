"""Modular multi-tool plugin package for Paperduck."""

from src.tools.ai_assist import AiAssistPlugin
from src.tools.base import ToolPlugin, ToolRegistry
from src.tools.deadlines import DeadlinesPlugin
from src.tools.errands import ErrandsPlugin
from src.tools.growth import DevGrowthPlugin
from src.tools.project import ProjectPlugin

__all__ = [
    "AiAssistPlugin",
    "DeadlinesPlugin",
    "DevGrowthPlugin",
    "ErrandsPlugin",
    "ProjectPlugin",
    "ToolPlugin",
    "ToolRegistry",
]
