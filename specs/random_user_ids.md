# Random user IDs: show people, not IDs

## Status

- **Branch**: `fix/random-user-ids`
- **Category**: fix / frappe v17 compatibility
- **Planned at**: 2026-12-16

## Why this matters

Frappe v17 gives new users a random ID (`User.name`), such as `b97iild7m3`, instead of their email ([frappe#47933](https://github.com/frappe/frappe/pull/47933), [migration guide](https://github.com/frappe/frappe/wiki/User-IDs-in-Frappe-v17)). Old users keep their email as ID.

The wiki sends no email and compares IDs with IDs in its permission checks, so those parts are fine. But the UI shows raw user IDs in five places. With email IDs that looked like an email. Now it shows a hash:

1. The owner line under each row on the Change Requests page (`ContributionsPanel.vue`).
2. The reviewer avatars on that page (`AssigneeAvatars.vue`, from `_assign`).
3. The options in the Assign Reviewer dialog (`AssignDialog.vue`, `full_name (name)`).
4. "Last edited by" in page settings (`PageSettingsPanel.vue`, `modified_by`).
5. The reviewer after the review comment in the space strip (`SpaceModeStrip.vue`, `reviewed_by`).

The E2E teardown also finds throwaway users by `name like 'e2e-%@example.com'`, which misses users with random IDs, so each run leaks users.

## Approach

One cause, one fix: the frontend renders raw IDs.

- `wiki.api.get_user_cards(users)` returns the name and image of each user, reusing `user_cards` from the change request module. Logged-in users only, at most 100 IDs a call.
- `useUserCards` (frontend) caches cards by user ID and fetches only the missing ones. Every spot above reads names from it.
- The Assign Reviewer dialog labels each person `full_name (email)`.
- The E2E teardown filters on `email`.

Constraints:

- CI also runs on Frappe `version-15`, so no `get_user_by_email` or `get_user_display_id` (v16.62+).
- No `email_as_user_id_in_tests` hook: the tests already pass with random IDs.

## Tests

- Python: `get_user_cards` returns a random-ID user's full name, and refuses Guest.
- Playwright: a user seeded by email owns a change request and is assigned to it. The Change Requests page, the avatar tooltip and the assign dialog show their name and email, never their ID.

## Progress

- [x] Reproduce on Frappe develop (with frappe#47933): the Change Requests row showed the author as `8kkugu9mcm` and the reviewer avatar as "4". `e2e/tests/user-names.spec.ts` fails on the develop frontend.
- [x] Fix (PR 1). The same spec passes. `TestUserCards` fails with the endpoint reverted and passes with it.
- [x] Full suites on Frappe develop, MariaDB:
  - Python: 742 tests pass. 11 errored only because the long local site name made Frappe's Connected App test record exceed 140 characters; they pass with a short `host_name`.
  - Playwright: 372 pass. 8 failures were local only: 7 hit the dev server's own web restart (`ECONNREFUSED`) and pass on rerun, and 1 (`cloud-billing.spec.ts:192`) fails because Pilot writes `pilot_endpoint` into a local site, which makes Frappe treat it as a Frappe Cloud site.
  - vitest 338 pass; biome, ruff and semgrep clean.
- [x] E2E teardown fix (PR 2): the sweep took leaked e2e users from 32 enabled to 0.

Notes:

- A `list[str]` argument fails over GET: the query value reaches the type check as a string. `get_user_cards` takes POST, like `get_space_stats`.
