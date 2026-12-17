# Wiki v3 change-request API reference

```
CR = wiki.frappe_wiki.doctype.wiki_change_request.wiki_change_request
```

All calls: `POST /api/method/<dotted.path>`, named params as JSON body. Source (optional):
`wiki/frappe_wiki/doctype/wiki_change_request/wiki_change_request.py` in `frappe/wiki`.
`scripts/wikictl.py` wraps the common paths; use this file for the rest.

## Data model

| DocType | Role |
|---|---|
| **Wiki Space** | `main_revision` (published pointer), `root_group` (a Wiki Document name), `allow_contributions`, `git_synced`, `roles` child table (Wiki Space Role: `role` + `permission_level` Read\|Write) |
| **Wiki Change Request** | A branch: pins `base_revision`, owns mutable `head_revision`. Plus `status`, `operation_version`, `review_comment`, `reviewed_by/at`, `merge_revision`, `merged_by/at`, `outdated` |
| **Wiki Revision** | Immutable snapshot. `tree_hash` / `content_hash` drive change detection. Flags: `is_working`, `is_overlay`, `is_merge`, `hashes_stale` |
| **Wiki Revision Item** | One page in one revision. Not a child table. `doc_key`, `parent_key` (parent's doc_key, not a Link), `route`, `slug`, `order_index`, `content_blob`, `is_deleted` tombstone |
| **Wiki Content Blob** | Content-addressed by `hash`, deduped. `content_type` default `"markdown"` |
| **Wiki Document** | Live published tree (NestedSet), reconciled from the merge revision. Shares `doc_key` with its Revision Item |
| **Wiki Merge Conflict** | `conflict_type` (`content`\|`meta`\|`tree`), `status` (`Open`\|`Resolved`), `base/ours/theirs_payload`, `resolution` |

## Identifiers

| Name | Example | Notes |
|---|---|---|
| Space docname | `en0gc980kr` | What every API takes |
| Space route | `buzz` | Never an API argument |
| `doc_key` | `487291614eed` | Stable page identity; survives merge into the live tree |
| `temp_key` | `tmp-1` | Valid only within one `apply_cr_operations` call |

**`root_group` is overloaded.** `Wiki Space.root_group` is a *Wiki Document name*;
`get_cr_tree(...)["root_group"]` is the *doc_key*. Use the tree's value as `parent_key`.

`parent_key` / `target_parent_key` must be the tree's `root_group` or a node `doc_key` in
the CR. A null, empty or unknown parent, or a move under itself or a descendant, throws
`ValidationError` and writes nothing.

## Read

| Method | Params | Returns |
|---|---|---|
| `$CR.get_change_request` | `name` | Full CR dict, plus `reviewed_by_name` once reviewed |
| `$CR.list_change_requests` | `wiki_space`, `status?` | `[{name, title, status, base_revision, head_revision, merge_revision, outdated, modified, merged_at, merged_by, owner, ...}]`, newest first |
| `$CR.list_open_change_requests` | `wiki_space` | All `In Review` / `Changes Requested` / `Approved` CRs plus your open draft: `[{name, title, status, owner, owner_name, owner_image, modified, changed_doc_keys}]`, newest first. GET. |
| `$CR.get_cr_tree` | `name` | `{children: [nested nodes with _changeType], root_group: <doc_key>, operation_version: int, structure_version: int}` |
| `$CR.get_cr_page` | `name`, `doc_key` | `{doc_key, title, slug, route, is_group, is_tab, tab_icon, is_published, is_external_link, external_url, parent_key, order_index, document_name, content, content_hash}` |
| `$CR.diff_change_request` | `name`, `scope="summary"`, `doc_key?` | `summary` → `[{doc_key, change_type, title, is_group, is_tab, is_external_link, external_url}]`; `scope="page"` → `{doc_key, base, head, location}` with full content both sides. Once merged, compares pre-merge main with what landed (changes dropped by a conflict choice are left out) |
| `$CR.get_change_request_review` | `name` | `{author: {full_name, image}, reviewer: {full_name, image} or null, assignees: [{name, full_name, image}], pages: [{doc_key, change_type, title, ..., base, head, location}]}`; each side `{title, content, html}` or null; `location` is `{base, head}`, each `{path, position, total}` or null, `path` = ancestor titles. All changed pages in one call. Once merged, shows what landed. GET. |
| `$CR.check_outdated` | `name` | `0` \| `1`; also saved to `outdated` |
| `$CR.check_route_available` | `wiki_space`, `route`, `cr_name?`, `exclude_doc_key?` | `{route: <sanitized>, available: bool}`, **advisory only** |
| `wiki.api.get_space_capabilities` | `space` | `{can_read, can_write, can_contribute, can_delete}` |

`change_type` ∈ `added` \| `modified` \| `deleted` \| `reordered`.

## Create / edit

| Method | Params | Notes |
|---|---|---|
| `$CR.get_or_create_draft_change_request` | `wiki_space`, `title?` | → CR dict. Reuses caller's newest `Draft` / `Changes Requested` CR in the space, preferring one with changes; archives a stale empty draft first. Bootstraps `main_revision` if missing. |
| `$CR.create_change_request` | `wiki_space`, `title` (req), `description?` | → CR doc. Always fresh. |
| `$CR.update_change_request` | `name`, `title?`, `description?` | |

### `$CR.apply_cr_operations` (main write endpoint)

Params `name`, `base_version` (int \| null), `operations` (list \| JSON string),
`base_structure_version` (int \| null). One transaction per batch.

Success:
```json
{"ok": true, "current_version": 4,
 "temp_key_map": {"tmp-1": "487291614eed"},
 "items": [ /* serialized, with content for touched keys */ ],
 "deleted_doc_keys": ["..."],
 "change_summary": {"count": 1, "by_type": {"create_node": 1}},
 "changes": [ /* diff_change_request summary, after this batch */ ]}
```

Stale `base_version` returns **HTTP 200, exit 0**:
```json
{"ok": false, "error": "version_conflict", "current_version": 4,
 "message": "This draft has changed elsewhere. Reload latest."}
```

Optional narrower guards (on failure nothing in the batch is written):

- `base_content_hash` on `update_content`, from `content_hash` in `get_cr_page` or `items`.
  If the page changed and does not already hold this content:
  `{"ok": false, "error": "page_conflict", "doc_key": "...", "message": "..."}`
- `base_structure_version`, from `get_cr_tree`. If the tree changed:
  `{"ok": false, "error": "structure_conflict", "structure_version": 4, "message": "..."}`

A batch that creates, deletes, restores, moves or reorders returns `structure_version`.

`op_id` (string, max 64 chars, unique in the CR) makes an op idempotent. The server keeps
the last 200; a seen op is skipped, writes nothing, is exempt from the guards above, and its
page still appears in `items`. Ops without `op_id` always apply.

`TimestampMismatchError`: the batch waited on another write to the same CR. Nothing written; send again.

Temp keys resolve in `parent_key` / `doc_key` / `target_parent_key` of later ops in the same batch.

#### Operation types

| `type` | Fields |
|---|---|
| `create_node` | `doc_key` or `temp_key` (one req), `title` (req), `parent_key` (req), `slug`, `route`, `content`, `is_group`, `is_published` (default true), `is_external_link`, `external_url`, `order_index`, `is_tab`, `tab_icon` |
| `update_content` | `doc_key` (req), `content` (req), `title?`, `base_content_hash?` |
| `update_node` | `doc_key` (req), `fields{}` |
| `delete_node` | `doc_key` (req); cascades to descendants |
| `restore_node` | `doc_key` (req); undoes a deletion staged in this CR, with descendants |
| `move_node` | `doc_key` (req), `target_parent_key` (req), `order_index?` |
| `reorder_children` | `parent_key` (req), `ordered_doc_keys[]` (req) |

`id` is a client correlation string; not validated.

`doc_key` on `create_node` is caller-picked: 12-32 letters and digits, new. A key already
in Wiki Document or the CR's base revision throws and rolls back the batch. A key this CR
already created changes nothing and returns the page, so retry is safe.

#### `fields` allowlist for `update_node` / `update_cr_page`
- Scalars: `title`, `slug`, `route`, `external_url`, `tab_icon`
- Checkboxes: `is_group`, `is_published`, `is_external_link`, `is_deleted`, `is_tab`
- `content` (string)

`null` values are **silently dropped**; clear a field with `""`. `route` goes through
`sanitize_route`.

`update_content` differs from `update_node` + `content` only in that `items[]` echoes the content back.

### Legacy single-shot RPCs
For one-off metadata edits without version bookkeeping. Each takes a row lock, needs
`write` and an editable status, and bumps `operation_version`.

| Method | Params |
|---|---|
| `$CR.create_cr_page` | `name`, `parent_key`, `title`, `slug?`, `is_group=0`, `is_published=1`, `content?`, `order_index?`, `is_external_link=0`, `external_url?`, `is_tab=0`, `tab_icon?`, `route?` → new `doc_key` |
| `$CR.update_cr_page` | `name`, `doc_key`, `fields{}` |
| `$CR.move_cr_page` | `name`, `doc_key`, `new_parent_key`, `new_order_index?` |
| `$CR.reorder_cr_children` | `name`, `parent_key`, `ordered_doc_keys[]` |
| `$CR.delete_cr_page` | `name`, `doc_key` |

## Lifecycle

```
Draft ──submit──▶ In Review ──approve──▶ Approved ──merge──▶ Merged (terminal)
  ▲                  │ │
  │       withdraw ──┘ └──reject──▶ Rejected (terminal)
  │
  └── Changes Requested ◀── request_changes (from In Review or Approved)

Archived ◀── archive (from any status)
```

| Method | Params | From → to | Gate |
|---|---|---|---|
| `$CR.submit_change_request` | `name` | `{Draft, Changes Requested}` → `In Review` | `write`; throws unless `has_revision_changes` |
| `$CR.approve_change_request` | `name` | `{In Review}` → `Approved` | `_can_merge` |
| `$CR.request_changes` | `name`, `comment` (non-empty) | `{In Review, Approved}` → `Changes Requested` | `_can_merge` |
| `$CR.reject_change_request` | `name`, `comment` (non-empty) | `{In Review, Approved, Changes Requested}` → `Rejected` | `_can_merge` |
| `$CR.withdraw_change_request` | `name` | `{In Review}` → `Draft` | owner or manager |
| `$CR.merge_change_request` | `name` | `{Approved}` → `Merged` | `_can_merge`; returns merge revision name |
| `$CR.archive_change_request` | `name` | any → `Archived` | `write`, no status guard |

Editable in `Draft` and `Changes Requested` (`_EDITABLE_STATUSES`). In `In Review` and
`Approved`, only the owner and `_can_merge` users may edit. An edit keeps `In Review`, but
moves `Approved` back to `In Review` (needs re-approval before merge).

Merge: `base_revision == space.main_revision` → fast-forward; otherwise three-way.

## Merge conflicts

| Method | Params | Returns |
|---|---|---|
| `$CR.get_merge_conflicts` | `name` | Open conflicts: `[{name, doc_key, conflict_type, ours_payload, theirs_payload, ours_title, theirs_title, ours_content, theirs_content}]` |
| `$CR.resolve_merge_conflict` | `conflict_name`, `resolution` ∈ `"ours"`\|`"theirs"` | — |
| `$CR.retry_merge_after_resolution` | `name` | merge revision name; throws if any conflict is still Open |

Orientation in `_three_way_merge`:

```python
base_items   = get_revision_item_map(cr.base_revision)
ours_items   = get_revision_item_map(space.main_revision)          # ALREADY LIVE
theirs_items = get_effective_revision_item_map(cr.head_revision)   # THE CHANGE REQUEST
```

Resolution is **whole-item** (no text merge) and there is **no rebase**: `check_outdated`
only sets a flag. Once main moved, pick a side per conflicting page.
`resolve_merge_conflict` refuses once the CR is `Merged` or `Archived`.

## Permissions

`wiki/permissions.py`:

- `MANAGER_ROLES = {"System Manager", "Wiki Manager"}`; `Administrator` always passes.
- Per-space ACL in `Wiki Space.roles` (Read \| Write). Write wins on duplicates.
- `can_read_space`: manager, or any listed role. **No role rows = open space**: any
  logged-in non-Guest user.
- `can_write_space`: manager, or a role listed at Write. On an open space, global
  `Wiki Approver` is the writer.
- `can_contribute_to_space`: read AND (write OR `allow_contributions`).
- `assert_space_writable`: blocks all mutation on `git_synced` spaces.
- `_can_merge(wiki_space)` equals `can_write_space`; gates approve, request_changes, reject,
  merge and all conflict endpoints.

## Crawler rendering

Public `/<route>.md` and `llms.txt` need `can_read_space(space, "Guest")`, so a private
space 404s there even after a clean merge. Verify with `wikictl.py live <route>` (Wiki Document).

## frappectl mechanics

- `frappectl -s "$SITE" method call <path> -F key=value`: `-F` typed scalar,
  `-F 'key:=<raw JSON>'` for nested lists/dicts, `-f` forces string. `-s` goes before or after the subcommand.
- A server throw exits 1; a `version_conflict` body exits 0.
- `frappectl api method/<path> -X POST --input -` takes the JSON body on stdin. The only
  safe channel for markdown; `wikictl.py` uses it for every call.
- `frappectl doc list -f 'route like …'` has returned nothing on Wiki Document; list with
  `--all` and filter locally.
