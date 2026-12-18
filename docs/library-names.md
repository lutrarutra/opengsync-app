# Library Names

How a library gets its name, what the name means for multiplexed libraries, and who can change it.

- [Name and display name](#name-and-display-name)
- [Multiplexed libraries](#multiplexed-libraries)
- [Legacy names](#legacy-names)
- [Who can change the name](#who-can-change-the-name)
- [Code](#code)

## Name and display name

A library has two name columns. Only one of them is ever entered:

| Column | Shown as | What it is |
|---|---|---|
| `library.sample_name` | **Name** | The library's name, typed in at submission or in the edit forms. Libraries made from the same sample or multiplexing pool share it. |
| `library.name` | Everywhere a library is shown or linked | Read-only display name, always `<sample_name>_<library type identifier>`, e.g. `SYPH_10_10XGEX5P`. Used in library tables, links to the library page, the page title, plate wells, overview graphs, kanban cards and search results. |

`library.name` is never set directly. The `Library` model sets it (`Library._derive_name`) whenever `sample_name` or `type` is assigned, so creating a library, editing it in a form, re-pooling it or changing its type all keep the two columns in step. `Q.library.create` takes no `name` argument.

Only the library page's **Name** field and the edit forms show `library.sample_name` itself. Searching for a library matches both columns.

`library.sample_name` is **not** the name of the library's sample (`Sample.name`), which is why the forms label it **Name** and not "Sample Name". The two differ for every multiplexed library.

## Multiplexed libraries

A multiplexed library (10x Flex, OCM, oligo hashing, Parse) holds several samples. Here `library.sample_name` is the name of the multiplexing pool, entered at submission as the sample pool. The individual samples are separate `Sample` rows, linked through `sample_library_link`:

```
library.sample_name  SYPH_12                          (the pool)
library.name         SYPH_12_10XOMUX, SYPH_12_10XGEX5P, SYPH_12_10XVDJB, ...
samples              Donor_1, Donor_2, Donor_3        (Sample.name, via sample_library_link)
```

So the name rule is the same as for a library with one sample.

## Legacy names

Libraries created before the rule was enforced (ids up to 3362, submitted between July and November 2025) can have a name that does not follow it. On production, 985 of about 9,800 libraries:

- 949 start with the sample name but have a free-text suffix instead of the type identifier, e.g. `_POLYARNA`, `_QUANT`, `_Custom`, `_abTCR`.
- 36 do not start with the sample name at all, e.g. `S001_RRNADEPL` with sample name `A001` (request 161), and the Parse sublibraries of request 165.

All of them are sequenced or shared, so their names are already in sample sheets and FASTQ files. They are not migrated. A legacy name is only replaced when that library's sample name or type actually changes: saving a form that re-assigns the same values leaves it alone.

## Who can change the name

The Name field (`sample_name`) can be changed in:

- **Edit Library** on the library page (one library)
- **Edit Libraries** from a request or lab prep (several at once)
- **Sample Pooling** in a mux lab prep, which renames a re-used library after its new pool

Access follows `Q.library.edit_access_level`: the library's normal access level (`Q.library.access_level`, where customers have WRITE while the request is a draft and insiders always do), except that a **sequenced library** (`LibraryStatus.sequenced()`: Sequenced, Shared, Archived) is read-only for everyone but admins. Its name may already be in sample sheets, FASTQ files and delivered data, so renaming it is a deliberate admin action. The same applies to the other fields of these forms (type, service, protocol, status).

Other library actions (properties, QC, indices, data paths) keep their own access rules.

## Code

| What | Where |
|---|---|
| Name derivation | `packages/opengsync-db/opengsync_db/models/Library.py` (`Library.make_name`, `Library._derive_name`) |
| Edit access | `packages/opengsync-db/opengsync_db/queries/library.py` (`edit_access_level`, `edit_permissions`) |
| Sequenced statuses | `packages/opengsync-db/opengsync_db/categories/LibraryStatus.py` (`LibraryStatus.sequenced`) |
| Request dependency | `services/backend/server/core/dependencies.py` (`library_edit_permissions`, not cached) |
| Batch check helper | `services/backend/server/forms/common/library_edit.py` (`not_editable`) |
| Forms | `forms/models/LibraryForm.py`, `forms/workflows/relib/`, `forms/actions/SamplePoolingAction.py` |
