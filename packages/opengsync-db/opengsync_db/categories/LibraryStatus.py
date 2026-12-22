from dataclasses import dataclass

from .ExtendedEnum import DBEnum, ExtendedEnum


@dataclass(eq=False, frozen=True)
class LibraryStatusEnum(DBEnum):
    label: str
    icon: str
    description: str
    

class LibraryStatus(ExtendedEnum):
    label: str
    icon: str
    description: str
    DRAFT = LibraryStatusEnum(0, "Draft", "✍🏼", "Draft plan of the library")
    SUBMITTED = LibraryStatusEnum(1, "Submitted", "🚀", "Submitted plan with sequencing request for review")
    ACCEPTED = LibraryStatusEnum(2, "Accepted", "👍", "Library plan was accepted for sequencing")
    PREPARING = LibraryStatusEnum(3, "Preparing", "🔬", "Library is being prepared for sequencing")
    STORED = LibraryStatusEnum(4, "Stored", "📦", "Library is received and stored")
    POOLED = LibraryStatusEnum(5, "Pooled", "🧪", "Library is prepared and pooled and ready for sequencing")
    SEQUENCED = LibraryStatusEnum(6, "Sequenced", "✅", "Sequencing is finished")
    SHARED = LibraryStatusEnum(7, "Shared", "📤", "Sequencing data is shared with the customer(s)")
    FAILED = LibraryStatusEnum(10, "Failed", "❌", "Sequencing of the library could not be completed")
    REJECTED = LibraryStatusEnum(11, "Rejected", "⛔", "Library was not accepted to be sequenced by staff")
    ARCHIVED = LibraryStatusEnum(12, "Archived", "🗃️", "Library is sequenced and the data is archived")
    REMOVED = LibraryStatusEnum(13, "Removed", "🗑️", "Library was removed")
    QC_PENDING = LibraryStatusEnum(14, "QC Pending", "🧪", "Library is awaiting quality control")
    QC_COMPLETED = LibraryStatusEnum(15, "QC Completed", "✅", "Quality control is completed for the library")
    QC_FAILED = LibraryStatusEnum(16, "QC Failed", "❌", "Library did not pass quality control")

    @classmethod
    def sequenced(cls) -> frozenset["LibraryStatus"]:
        """Library was sequenced: its name may be in sample sheets and FASTQ files."""
        return frozenset([cls.SEQUENCED, cls.SHARED, cls.ARCHIVED])

    @classmethod
    def qc_done(cls) -> frozenset["LibraryStatus"]:
        """Library needs no more QC: QC completed or failed, or dropped (failed, rejected, archived, removed)."""
        return frozenset([cls.QC_COMPLETED, cls.QC_FAILED, cls.FAILED, cls.REJECTED, cls.ARCHIVED, cls.REMOVED])

    @classmethod
    def finished(cls) -> frozenset["LibraryStatus"]:
        """Library needs no more work, so its project can be completed: shared, QC'd (completed or failed), or dropped."""
        return frozenset([cls.SHARED, cls.QC_COMPLETED, cls.QC_FAILED, cls.FAILED, cls.REJECTED, cls.ARCHIVED])

    @classmethod
    def cancelled(cls) -> frozenset["LibraryStatus"]:
        """Statuses a library can be cancelled with. A request whose libraries are all cancelled is archived by the
        Cancel Libraries workflow (not by the status worker). ARCHIVED also counts as sequenced."""
        return frozenset([cls.FAILED, cls.REJECTED, cls.ARCHIVED])

    @classmethod
    def qc_in_prep(cls) -> frozenset["LibraryStatus"]:
        """Statuses of a library in an open QC prep: awaiting QC, or marked failed (prep-table 'x') until completion."""
        return frozenset([cls.QC_PENDING, cls.QC_FAILED])

    @classmethod
    def qc_prep_addable(cls) -> frozenset["LibraryStatus"]:
        """Statuses a QC-only library can have when it is added to a QC prep."""
        return frozenset([cls.DRAFT, cls.SUBMITTED, cls.ACCEPTED, cls.STORED])

    @property
    def select_name(self) -> str:
        return self.icon

    @property
    def display_name(self) -> str:
        return f"{self.label} {self.icon}"