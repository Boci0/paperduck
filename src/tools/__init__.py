"""Modular multi-tool plugin package for Paperduck."""

from src.tools.ai_assist import AiAssistPlugin
from src.tools.base import ToolPlugin, ToolRegistry
from src.tools.errands import ErrandsPlugin
from src.tools.project import ProjectPlugin

__all__ = [
    "AiAssistPlugin",
    "ErrandsPlugin",
    "ProjectPlugin",
    "ToolPlugin",
    "ToolRegistry",
]
