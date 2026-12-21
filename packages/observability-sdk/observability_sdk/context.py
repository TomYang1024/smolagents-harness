"""为每个记录器保存独立的运行、步骤及请求标识。"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class EventContext:
    """只读的标识集合。子任务可共享它，也可以派生自己的上下文。"""

    fields: Mapping[str, str | int | bool | float | None]

    def __post_init__(self) -> None:
        """复制字段并冻结映射。列表或字典等非标量值会触发 TypeError。"""
        if any(
            not isinstance(v, (str, int, bool, float, type(None))) for v in self.fields.values()
        ):
            raise TypeError("bound context values must be scalar")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    def bind(self, **fields: str | int | bool | float | None) -> "EventContext":
        """用新字段覆盖同名标识并返回新上下文，父上下文保持原值。"""
        return EventContext({**self.fields, **fields})
