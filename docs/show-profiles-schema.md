# Show Profiles database

Create one Notion database (data source) named **Show Profiles**: one page per show, the
show's vfxprep profile (spec #771, #784). `package prepare` of kind `vfx_prep` copies the
page into the Package, with its Version; a later edit changes only new Packages. Add it to
the data-sources file as `show_profiles`. Without it, or for a show with no page, the
Package pins the studio SOP defaults (version `sop`).

The reader finds each property by its Notion property ID (see ADR 0002), so renaming a
property does not break reads; types must match. After creating the database run
`t6 admin snapshot` and `scripts/generate_models.py` (the committed IDs are placeholders).
Keep one live page per show; two make `package prepare` ask which.

| Property | Notion type | Meaning | Empty means (studio SOP) |
| --- | --- | --- | --- |
| Name | Title | Human-readable name. | |
| Project | Relation to Projects | The show. Required. | |
| Version | Text | Required; change it whenever the profile changes. | |
| Graphics track | Text | Premiere track whose graphics mark VFX shots, for example `V5`. | not set |
| Track names | Text | One `<video track>=<plate track name>` per line: `V1=PL01`. | `V1=PL01`, `V2=EL01` |
| Shot code pattern | Text | A regular expression a shot code must match. | any |
| Frame rate | Text | For example `23.976`. | read from the project |
| Naming pattern | Text | Name layout. | `{shot}_{category}_{task}_{track}` |
| Category rules | Text | One `<CATEGORY> \| <priority> \| <colour> \| <word>, <word>` per line (whole words, highest priority wins). | no rules |
| Default category | Text | Category when no rule matches. | `VFX` |

Blank lines are ignored. A bad line (no `=`, a non-numeric priority, an invalid pattern or
frame rate) refuses the prepare with rule `profile`; nothing is repaired.
