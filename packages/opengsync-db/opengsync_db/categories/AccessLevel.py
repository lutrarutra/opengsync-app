from dataclasses import dataclass
from .ExtendedEnum import DBEnum, ExtendedEnum

@dataclass(eq=False, frozen=True)
class AccessLevelEnum(DBEnum):
    label: str
    icon: str


class AccessLevel(ExtendedEnum):
    label: str
    icon: str
    
    ADMIN = AccessLevelEnum(100, "Admin", "🤓")
    INSIDER = AccessLevelEnum(90, "Insider", "👥")
    WRITE = AccessLevelEnum(20, "Write", "📝")
    READ = AccessLevelEnum(10, "Read", "👀")
    NONE = AccessLevelEnum(0, "None", "🚫")

    @classmethod
    def from_db(cls, value) -> "AccessLevel":
        # Never a placeholder: access levels are compared by id, so an unknown level would rank above or between
        # the known ones. They are computed in SQL from these members, not stored, so unknown ids should not occur.
        return cls.get(value)

    @property
    def select_name(self) -> str:
        return self.icon