"""Plugin entry plus the four public seams of the QQ Russian roulette game.

The top-level package surface is deliberately narrow (ADR-0006): it exposes
exactly the four symbols other plugins consume - ``GroupRef``,
``PostgresRouletteStorage``, ``get_roulette_observation`` and
``register_roulette_management_api``.  Every other type lives in its defining
submodule (``command_service`` / ``domain`` / ``mapper`` / ``storage``) and must
be imported from there, so this package never becomes a forwarding facade.

Importing the package also wires the plugin into NoneBot: the ``require()``
declarations below, the side-effect imports of ``lifecycle`` (one driver startup
and one shutdown hook) and ``qq`` (the single group-@ matcher), and
``__plugin_meta__`` for help and doc discovery.

The persistence imports register SQLModel metadata only; they do not open a
connection or execute DDL.  Database/session ownership remains with callers.
"""

from nonebot.plugin import PluginMetadata, require

require("character_binding")
require("config_manager")
require("nonebot_plugin_apscheduler")
# The QQ adapter layer consumes the group-admission handoff token written into
# the event state; declare the dependency explicitly and import its public
# top-level surface only.
require("group_admission")

# Importing the QQ subpackage registers its group-@ matcher.  The matcher stays
# inert until the composition root installs the adapter, so importing it has no
# side effect on a deployment where the roulette plugin is disabled.
# Importing the lifecycle module registers exactly one driver startup / shutdown
# hook; it is the single NoneBot / APScheduler adapter (TSK-261).
from . import (
    lifecycle,  # noqa: F401
    qq,  # noqa: F401
)
from .help_copy import help_usage

__plugin_meta__ = PluginMetadata(
    name="俄罗斯轮盘",
    description="QQ 群俄罗斯轮盘小游戏",
    usage=help_usage(),
)

#: 外部消费面（ADR-0006）：只导出其他插件真正引用的四个符号。
from .domain import GroupRef
from .lifecycle import get_roulette_observation
from .management_api import register_roulette_management_api
from .storage import PostgresRouletteStorage

__all__ = [
    "GroupRef",
    "PostgresRouletteStorage",
    "get_roulette_observation",
    "register_roulette_management_api",
]
