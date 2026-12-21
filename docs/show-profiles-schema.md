# Show Profiles database

Create one Notion database (data source) named **Show Profiles**, one page per
show. Name is the show name, matched exactly. A show with no page uses the
studio defaults for every field. A blank property also takes the studio
default. `vfxprep prepare` copies the profile, with its Version, into the
Package (`spec.show_profile`), so a later edit in Notion changes only new
Packages.

| Property | Notion type | Meaning (studio default) |
| --- | --- | --- |
| Name | Title | Show name. |
| Version | Text | Required. Change it whenever any field changes. |
| Graphics track | Text | Premiere video track that holds the VFX graphics, such as `V3` (default `V3`). |
| Track names | Text | One `V1 = PL01` per line (default `V1 = PL01`, `V2 = EL01`). |
| Shot-code pattern | Text | Regular expression a shot code must match (default `^[A-Z][A-Z0-9]*_\d{3,}$`). |
| Frame rate | Number | Frames per second (default 24). |
| Naming pattern | Text | Per-shot timeline name. Only `{shot}`, `{category}`, `{task}`, `{track}`; `{shot}` and `{track}` are required (default `{shot}_{category}_{task}_{track}`). |
| Category rules | Text | One `Category \| Colour \| regex` per line, first match wins (default: the studio rules in `t6.deliverables.vfxprep.rules.categories`). |

Bad text (a track that is not `V<number>`, a regular expression that does not
compile, an unknown naming field) refuses the prepare and names the page. Two
pages with the same name are ambiguous: the prepare lists both. The schema
snapshot records no property IDs for this database yet, so the reader finds the
properties by name until `t6 admin snapshot` is run against the live database.
