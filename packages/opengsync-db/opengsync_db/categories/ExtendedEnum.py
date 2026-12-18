import enum
import logging
import operator
import threading
import types
import typing
import pandas as pd
from dataclasses import MISSING, dataclass, fields
from typing import Any, TypeVar
T = TypeVar("T", bound="ExtendedEnum")

logger = logging.getLogger("opengsync_db")

# Placeholders for ids this version does not know, keyed by (enum class, id). Kept out of the enum's own
# _value2member_map_ so that cls(id) and cls.get(id) still reject unknown ids.
_UNKNOWN_MEMBERS: dict[tuple[type, int], "ExtendedEnum"] = {}
_UNKNOWN_LOCK = threading.Lock()

UNKNOWN_ICON = "❓"


def _unknown_default(field_name: str, field_type: Any, id: int) -> Any:
    """Generic value of a dataclass field in a placeholder for an unknown id."""
    if field_name in ("label", "description"):
        return f"Unknown ({id})"
    if field_name == "icon":
        return UNKNOWN_ICON
    origin = typing.get_origin(field_type)
    if origin in (typing.Union, types.UnionType):
        return None  # Optional[...] fields
    if field_type is bool:
        return False
    if field_type is str:
        return "?"
    if field_type is list or origin is list:
        return []
    return None


class ExtendedEnum(enum.IntEnum):
    id: int

    def __new__(cls, data: Any):
        dataclass_fields = fields(data)
        if not dataclass_fields:
            raise TypeError("ExtendedEnum value must be a dataclass instance")
        cls._db_data_cls = type(data)  # used to build placeholders for unknown ids, see from_db
        value = getattr(data, dataclass_fields[0].name)
        obj = int.__new__(cls, value)
        obj._value_ = value
        ExtendedEnum._set_data_fields(obj, data)
        return obj

    @staticmethod
    def _set_data_fields(obj: "ExtendedEnum", data: Any) -> None:
        for field in fields(data):
            field_name = field.name
            field_value = getattr(data, field_name)
            if field_name == 'name':
                setattr(obj, 'label', field_value.replace("_", " ").title())
            else:
                setattr(obj, field_name, field_value)

    @classmethod
    def _unknown_data(cls, id: int) -> Any:
        """Data of the placeholder for an id this version does not know. Override in an enum for better defaults
        than the generic ones (dataclass defaults, else by field type: str "?", bool False, list [], other None)."""
        data_cls = cls._db_data_cls
        try:
            hints = typing.get_type_hints(data_cls)
        except Exception:
            hints = {}
        values: dict[str, Any] = {}
        for field in fields(data_cls):
            if field.name == "id":
                values["id"] = id
            elif field.name in ("label", "description", "icon"):
                values[field.name] = _unknown_default(field.name, None, id)
            elif field.default is not MISSING:
                values[field.name] = field.default
            elif field.default_factory is not MISSING:
                values[field.name] = field.default_factory()
            else:
                values[field.name] = _unknown_default(field.name, hints.get(field.name, field.type), id)
        return data_cls(**values)

    @classmethod
    def from_db(cls: type[T], value: Any) -> T:
        """Enum member for an id read from the database.

        Unlike get(), an id this version does not know gives a placeholder instead of raising: an instance of the
        enum with the real id (so saving the row writes it back unchanged), named UNKNOWN_<id>, labelled
        "Unknown (<id>)" and with is_unknown True. Placeholders are never members: list(cls), as_dict(),
        as_selectable(), cls(id) and cls.get(id) do not see them. Use this only for values read from the database,
        never to validate input.
        """
        if isinstance(value, cls):
            return value
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError(f"{value} is not a valid {cls.__name__}")
            id = int(value)
        else:
            try:
                id = operator.index(value)
            except TypeError:
                raise ValueError(f"{value} is not a valid {cls.__name__}") from None

        member = cls.as_dict().get(id)
        if member is not None:
            return member

        key = (cls, id)
        placeholder = _UNKNOWN_MEMBERS.get(key)
        if placeholder is not None:
            return placeholder  # type: ignore[return-value]
        with _UNKNOWN_LOCK:
            placeholder = _UNKNOWN_MEMBERS.get(key)
            if placeholder is None:
                placeholder = int.__new__(cls, id)
                placeholder._value_ = id
                placeholder._name_ = f"UNKNOWN_{id}"
                ExtendedEnum._set_data_fields(placeholder, cls._unknown_data(id))
                placeholder._unknown_placeholder = True
                _UNKNOWN_MEMBERS[key] = placeholder
                logger.warning(
                    "%s id %s is unknown to this opengsync-db version; upgrade the opengsync-db package.",
                    cls.__name__, id,
                )
        return placeholder  # type: ignore[return-value]

    @property
    def is_unknown(self) -> bool:
        """True for a placeholder of an id this version does not know (see from_db)."""
        return getattr(self, "_unknown_placeholder", False)

    def __arrow_value__(self):
        return self.id

    def __bool__(self) -> bool:
        # members are always truthy, even when their id is 0 (e.g. DRAFT, CUSTOM)
        return True

    @classmethod
    def _missing_(cls, value):
        return cls.as_dict().get(value)
    
    def __reduce_ex__(self, protocol):
        return int, (self._value_,)

    @classmethod
    def to_categorical(cls, series: pd.Series) -> pd.Series:
        return pd.Categorical(series, categories=list(cls), ordered=True)  # type: ignore

    def __str__(self) -> str:
        return f"{self.__class__.__name__}[{self.name}]"
    __repr__ = __str__

    @property
    def display_name(self) -> str:
        return getattr(self, 'label', self.name.replace("_", " ").title())
    
    @property
    def select_name(self) -> str:
        return self.id.__str__()
    
    def check_type(self, other: Any) -> None:
        if not isinstance(other, ExtendedEnum) and not isinstance(other, int):
            raise TypeError(f"Cannot compare {self.__class__.__name__} with {type(other).__name__}")
        if self.__class__ is not other.__class__ and not isinstance(other, int):
            raise TypeError(f"Cannot compare {self.__class__.__name__} with {other.__class__.__name__}")
    
    def __eq__(self, other: Any) -> bool:
        if pd.isna(other):
            return False
        self.check_type(other)
        return self.id == other.id if isinstance(other, ExtendedEnum) else self.id == other

    def __lt__(self, other: Any) -> bool:
        self.check_type(other)
        return self.id < other.id if isinstance(other, ExtendedEnum) else self.id < other

    def __le__(self, other: Any) -> bool:
        self.check_type(other)
        return self.id <= other.id if isinstance(other, ExtendedEnum) else self.id <= other

    def __gt__(self, other: Any) -> bool:
        self.check_type(other)
        return self.id > other.id if isinstance(other, ExtendedEnum) else self.id > other

    def __ge__(self, other: Any) -> bool:
        self.check_type(other)
        return self.id >= other.id if isinstance(other, ExtendedEnum) else self.id >= other

    @classmethod
    def as_list(cls: type[T]) -> list[T]:
        return list(cls)

    @classmethod
    def as_dict(cls: type[T]) -> dict[int, T]:
        return {item.id: item for item in cls}

    @classmethod
    def as_tuples(cls: type[T]) -> list[tuple[int, T]]:
        return [(item.id, item) for item in cls]
    
    @classmethod
    def names(cls: type[T]) -> list[str]:
        return [item.display_name for item in cls]
    
    @classmethod
    def as_selectable(cls) -> list[tuple[int, str]]:
        return [(item.id, item.display_name) for item in cls]
    
    @classmethod
    def get(cls: type[T], value: Any) -> T:
        if isinstance(value, cls):
            return value
        if isinstance(value, int):
            member = cls._missing_(value)
            if member is not None:
                return member
        if isinstance(value, float):
            try:
                int_value = int(value)
                member = cls._missing_(int_value)
                if member is not None:
                    return member
            except ValueError:
                pass
        raise ValueError(f"{value} is not a valid {cls.__name__}")
    
    def __hash__(self):
        return hash(self.id)
    
    @classmethod
    def map_series(cls: type[T], series: pd.Series, na_action: str | None = "ignore") -> pd.Series:
        return pd.Series([cls.get(val) if pd.notna(val) else None for val in series], dtype="object") if na_action == "ignore" else pd.Series([cls.get(val) for val in series], dtype="object")
        

@dataclass(frozen=True)
class DBEnum:
    id: int