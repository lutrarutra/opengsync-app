from dataclasses import dataclass

from .ExtendedEnum import DBEnum, ExtendedEnum
from .FlowCellType import FlowCellType


@dataclass(eq=False, frozen=True)
class ExperimentWorkFlowEnum(DBEnum):
    label: str
    volume_target_ul: float | None  # None: no default total volume
    flow_cell_type: FlowCellType
    combined_lanes: bool
    load_sequencer_workflow_checklist: str | None = None


class ExperimentWorkFlow(ExtendedEnum):
    label: str
    volume_target_ul: float | None  # None: no default total volume
    flow_cell_type: FlowCellType
    combined_lanes: bool
    load_sequencer_workflow_checklist: str | None

    NOVASEQ_6K_SP_STD = ExperimentWorkFlowEnum(1, "NovaSeq SP Standard", 120, FlowCellType.NOVASEQ_6K_SP, True)
    NOVASEQ_6K_SP_XP = ExperimentWorkFlowEnum(2, "NovaSeq SP XP", 30, FlowCellType.NOVASEQ_6K_SP, False)
    
    NOVASEQ_6K_S1_STD = ExperimentWorkFlowEnum(3, "NovaSeq S1 Standard", 120, FlowCellType.NOVASEQ_6K_S1, True)
    NOVASEQ_6K_S1_XP = ExperimentWorkFlowEnum(4, "NovaSeq S1 XP", 30, FlowCellType.NOVASEQ_6K_S1, False)

    NOVASEQ_6K_S2_STD = ExperimentWorkFlowEnum(5, "NovaSeq S2 Standard", 170, FlowCellType.NOVASEQ_6K_S2, True)
    NOVASEQ_6K_S2_XP = ExperimentWorkFlowEnum(6, "NovaSeq S2 XP", 30, FlowCellType.NOVASEQ_6K_S2, False)

    NOVASEQ_6K_S4_STD = ExperimentWorkFlowEnum(7, "NovaSeq S4 Standard", 320, FlowCellType.NOVASEQ_6K_S4, True)
    NOVASEQ_6K_S4_XP = ExperimentWorkFlowEnum(8, "NovaSeq S4 XP", 50, FlowCellType.NOVASEQ_6K_S4, False)

    MISEQ_v3 = ExperimentWorkFlowEnum(10, "MiSeq v3", 20, FlowCellType.MISEQ_V3, True)
    MISEQ_v2 = ExperimentWorkFlowEnum(11, "MiSeq v2", 21, FlowCellType.MISEQ_V2, True)
    MISEQ_MICRO_v2 = ExperimentWorkFlowEnum(12, "MiSeq Micro v2", 22, FlowCellType.MISEQ_MICRO_V2, True)
    MISEQ_NANO_v2 = ExperimentWorkFlowEnum(13, "MiSeq Nano v2", 23, FlowCellType.MISEQ_NANO_V2, True)

    NOVASEQ_X_1B = ExperimentWorkFlowEnum(100, "NovaSeq X 1.5B", None, FlowCellType.NOVASEQ_X_1B_ILLUMINA, True, "novaseq_x.md")
    NOVASEQ_X_10B = ExperimentWorkFlowEnum(101, "NovaSeq X 10B", None, FlowCellType.NOVASEQ_X_10B_ILLUMINA, True, "novaseq_x.md")
    NOVASEQ_X_25B = ExperimentWorkFlowEnum(102, "NovaSeq X 25B", None, FlowCellType.NOVASEQ_X_25B_ILLUMINA, True, "novaseq_x_25B.md")
    NOVASEQ_X_5B = ExperimentWorkFlowEnum(106, "NovaSeq X 5B", None, FlowCellType.NOVASEQ_X_5B_ILLUMINA, True, "novaseq_x.md")

    NOVASEQ_X_1B_XP = ExperimentWorkFlowEnum(103, "NovaSeq X 1.5B XP", None, FlowCellType.NOVASEQ_X_1B_ILLUMINA, False, "novaseq_x.md")
    NOVASEQ_X_10B_XP = ExperimentWorkFlowEnum(104, "NovaSeq X 10B XP", None, FlowCellType.NOVASEQ_X_10B_ILLUMINA, False, "novaseq_x.md")
    NOVASEQ_X_25B_XP = ExperimentWorkFlowEnum(105, "NovaSeq X 25B XP", None, FlowCellType.NOVASEQ_X_25B_ILLUMINA, False, "novaseq_x_25B.md")
    NOVASEQ_X_5B_XP = ExperimentWorkFlowEnum(107, "NovaSeq X 5B XP", None, FlowCellType.NOVASEQ_X_5B_ILLUMINA, False, "novaseq_x.md")

    @property
    def display_name(self) -> str:
        return self.label

    @classmethod
    def novaseq_6k_workflows(cls) -> list["ExperimentWorkFlow"]:
        return [
            cls.NOVASEQ_6K_SP_STD,
            cls.NOVASEQ_6K_SP_XP,
            cls.NOVASEQ_6K_S1_STD,
            cls.NOVASEQ_6K_S1_XP,
            cls.NOVASEQ_6K_S2_STD,
            cls.NOVASEQ_6K_S2_XP,
            cls.NOVASEQ_6K_S4_STD,
            cls.NOVASEQ_6K_S4_XP,
        ]
    
    @classmethod
    def miseq_workflows(cls) -> list["ExperimentWorkFlow"]:
        return [
            cls.MISEQ_v3,
            cls.MISEQ_v2,
            cls.MISEQ_MICRO_v2,
            cls.MISEQ_NANO_v2,
        ]
    
    @classmethod
    def novaseq_x_workflows(cls) -> list["ExperimentWorkFlow"]:
        return [
            cls.NOVASEQ_X_1B,
            cls.NOVASEQ_X_5B,
            cls.NOVASEQ_X_10B,
            cls.NOVASEQ_X_25B,
            cls.NOVASEQ_X_1B_XP,
            cls.NOVASEQ_X_5B_XP,
            cls.NOVASEQ_X_10B_XP,
            cls.NOVASEQ_X_25B_XP,
        ]