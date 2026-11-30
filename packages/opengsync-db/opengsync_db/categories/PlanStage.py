from dataclasses import dataclass

from .ExtendedEnum import DBEnum, ExtendedEnum


@dataclass(eq=False, frozen=True)
class PlanStageEnum(DBEnum):
    label: str
    description: str


class PlanStage(ExtendedEnum):
    """How sure the lab is about a planned pool (pool design) that is not yet linked to a request or pool.

    Set by hand on the planning board. Once a request or pool is linked, the board places the card by
    that record's status instead, and this value is ignored.
    """
    label: str
    description: str

    HEARD_ABOUT = PlanStageEnum(0, "Heard about", "Mentioned by word of mouth, nothing agreed yet")
    AGREED = PlanStageEnum(1, "Agreed", "Scope and timing are settled, no request in the platform yet")
