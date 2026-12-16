# Random user IDs: show people, not IDs

## Status

- **Branch**: `fix/random-user-ids`
- **Category**: fix / frappe v17 compatibility
- **Planned at**: 2026-12-16

## Why this matters

Frappe v17 gives new users a random ID (`User.name`), such as `b97iild7m3`, instead of their email ([frappe#47933](https://github.com/frappe/frappe/pull/47933), [migration guide](https://github.com/frappe/frappe/wiki/User-IDs-in-Frappe-v17)). Old users keep their email as ID.

The wiki sends no email and compares IDs with IDs in its permission checks, so those parts are fine. But the UI shows raw user IDs in five places. With email IDs that looked like an email. Now it shows a hash:

1. The owner line under each row on the Change Requests page (`ContributionsPanel.vue`).
2. The reviewer avatars on that page and on the review page (`AssigneeAvatars.vue`, from `_assign`).
3. The options in the Assign Reviewer dialog (`AssignDialog.vue`, `full_name (name)`).
4. "Edited by" in page settings (`PageSettingsPanel.vue`, `modified_by`).
5. The reviewer after the review comment in the space strip (`SpaceModeStrip.vue`, `reviewed_by`).

The E2E teardown also found throwaway users by `name like 'e2e-%@example.com'`, which misses users with random IDs, so each run leaked users.

## Approach

The server puts names in the responses it already sends, as history and review already do with `user_cards` (now in `wiki/utils.py`). Names only reach people who can read the record, and there is no general user lookup.

- Change Requests page: its list resource calls `list_change_request_feed`, a `frappe.get_list` with the same filters, checked as `frappe.client.get_list` checks them, that adds `owner_name`, `owner_image` and `assignees` (`[{name, full_name, image}]`).
- Review page: `get_change_request_review` adds `assignees`, so the page drops its separate `_assign` fetch.
- Space strip: change request dicts (`get_change_request`, `get_editable_change_request`, `get_or_create_draft_change_request`) carry `reviewed_by_name`. "Edit change request" on the review page passes it along with the document.
- Page settings: `get_last_editor(name)` returns the last editor's card, after a read check on the page.
- The Assign Reviewer dialog labels each person `full_name (email)`.

Rejected:

- A `get_user_cards(ids)` endpoint and a client cache (the first version). Any logged-in user, portal users too, could read the name and image of any user ID. It also needed batching above 100 IDs.
- `frappe.client.get_list` on User, as lms does. Wiki users are often Website Users (`add_wiki_user_role` adds the role after insert), so they have no `select` on User.

Constraints:

- CI also runs on Frappe `version-15`, so no `get_user_by_email` or `get_user_display_id` (v16.62+).
- No `email_as_user_id_in_tests` hook: the tests already pass with random IDs.

## Tests

- Python: the feed names the owner and assignees and hides what an outsider cannot read; the review names the assignees; a change request names its reviewer; `get_last_editor` names the editor and refuses an outsider.
- Playwright (`e2e/tests/user-names.spec.ts`): users seeded by email own, review and edit. The Change Requests row, both avatar tooltips, the assign dialog, page settings and the space strip show names, never IDs.

## Progress

- [x] Reproduce on Frappe develop (with frappe#47933): the Change Requests row showed the author as `8kkugu9mcm` and the reviewer avatar as "4". `e2e/tests/user-names.spec.ts` fails on the develop frontend.
- [x] Fix, first version with `get_user_cards`. Spec passes.
- [x] E2E teardown sweeps by email (#1022, merged).
- [x] Review by Codex and Gemini. Both flagged the open lookup endpoint and recommended names in the responses. Gemini also found >100 IDs breaking the list, and `space-change-requests.spec.ts` deleting its user by email.
- [x] Rework: names in the responses, as above. Each new Python test fails with its name field reverted. Both Playwright tests fail on the develop frontend and pass with the fix. 89 Playwright tests on the touched screens pass. vitest 338, biome and ruff clean. Semgrep's two hits are on lines this change does not touch.
- [x] `space-change-requests.spec.ts` deletes its reader by ID.
- [x] Second review. Codex found nothing serious. Gemini found that the feed skipped the filter check `frappe.client.get_list` runs (`validate_args`), a stale "Edited by" name when page settings stays open across pages, a missing reviewer name when "Edit change request" is clicked before the review loads, and `_assign` values that could crash the parse. All fixed. Its `Name (null)` finding does not apply: Frappe requires a user's email.
- [x] Third review. Codex found nothing. Gemini found that a failed review fetch broke "Edit change request", that page settings could still apply an older answer for the same page, and that the feed test owner was Administrator, whose ID equals their name. All fixed. Not done: clamping the feed's `limit`, since `limit=0` returns all readable rows exactly as `frappe.client.get_list` did for this page before.
- [x] Fourth review, Opus (high) and Gemini. Nothing serious. Both found that renaming a space's route left stale pages in the document cache, so `get_last_editor` and `get_page_html` could return old values: the rename now clears it. Also fixed: a paging test for the feed, the unused `owner_image` on feed rows, an out-of-date `_assign` comment in `change-request-flow.spec.ts`, "Edited by" no longer hides while its name loads, and `_assigned_users` returns `[]` for malformed `_assign` as the old frontend parse did.
