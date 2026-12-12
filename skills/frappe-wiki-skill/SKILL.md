---
name: frappe-wiki-skill
description: Author and publish Frappe Wiki pages through change requests with the wikictl.py helper. Use to add, edit, move, sync or delete pages in a wiki space, or for Wiki Change Request or apply_cr_operations work.
---

# Frappe Wiki authoring

A change request (CR) is a **branch**: write pages into it, then submit, approve and merge
to publish. Git intuition works, but conflict side names are inverted: see
[Merge conflicts](#merge-conflicts).

Needs Wiki v3 (Wiki Document, Wiki Change Request, Wiki Revision). Legacy v2 `Wiki Page`
has no CRs.

## The tool

`scripts/wikictl.py` wraps frappectl (stdlib only, Python 3.10+). Address a page by its
**slug path** below the space root (`guides/setup/install`) or by doc_key. The tool handles
versions, temp keys and stdin transport. Do not write `apply_cr_operations` JSON by hand.

```bash
wikictl() { python3 <this skill's folder>/scripts/wikictl.py "$@"; }
export WIKI_SITE=<frappectl profile>   # or -s on each call
```

Use a shell function, not an alias (no expansion in non-interactive shells) or a variable
(zsh does not split it).

## Before you start

The user owns the frappectl profile. Check it: `frappectl -s <profile> auth whoami`.

- User names a site: use that profile. Several profiles and no name: ask. No profile: stop
  and tell the user to make one.
- Run no other `auth` command. Do not set `FRAPPE_*` variables.
- Do all site actions through the tool or frappectl. Do not touch the site's database,
  files or bench, even when local. You do not need the wiki source.

`reference/cli.md`: every command. `reference/api.md`: raw API, for what the tool does not cover.

## Workflow

1. Resolve the space. Echo the result so a wrong guess shows before any write.
   ```bash
   wikictl space "buzz"      # Buzz → en0gc980kr  /buzz  can: read, write, contribute
   ```
   - Several or no matches: the tool lists spaces. Ask the user.
   - `git-synced`: stop. All writes are refused. Change the GitHub repo instead.
   - No `contribute`: stop. The CR would be unwritable.
   - No `write`: you can author and submit. Name who must approve.
2. Start a CR and export it.
   ```bash
   wikictl cr new buzz -t "Add onboarding guide"
   export WIKI_CR=<name it prints>
   ```
   `cr draft` reuses your newest open draft and warns if it holds changes. Use `cr new`
   when the old work is not yours to mix with.
3. Read only the part of the tree you need.
   ```bash
   wikictl tree guides -d 2
   wikictl cat guides/setup/install
   ```
4. Write pages.
   ```bash
   wikictl write guides/setup/install install.md      # create or replace
   wikictl write guides/new-area/intro intro.md --parents
   wikictl sync ./docs --at guides -n                  # preview a folder sync
   wikictl sync ./docs --at guides                     # then apply it
   wikictl set guides/old-name title="New title" slug=new-name
   wikictl mv guides/setup/install guides/start
   ```
   - `sync` does not overwrite a page or group whose text, title or publish flag changed on
     the wiki since the last sync. It lists it as a conflict and exits 1. Show the user both
     versions (`cat` and the local file). Use `--force` only when they say so.
   - The first sync into existing pages has no record, so every item that differs is a
     conflict. Expect this, compare, and ask before `--force`.
   - Content is **raw markdown**. HTML shows as literal text. The wiki shows the title, so
     do not start a page with a `#` heading.
5. Review.
   ```bash
   wikictl cr show                    # status, outdated check, change list
   wikictl diff guides/setup/install  # unified diff of one page
   ```
6. Publish.
   ```bash
   wikictl publish          # prints change list only; show it and the URLs to the user
   wikictl publish --yes    # after they agree: submit, approve, merge, verify
   ```
   After merge, `publish` checks every page is a live document and exits 1 if one is
   missing. `wikictl live buzz/guides` shows what readers see.

## One-way doors

No undo. Ask the user first. Do everything else without asking (`cr withdraw` or
`cr archive` reverses it).

1. **Merge** (`publish --yes`) publishes live. Show the change list and URLs first.
2. **Delete** (`rm --yes`) cascades to all pages below. `rm` without `--yes` lists them.
   Before merge, `set <doc_key> is_deleted=0` restores.
3. **Conflict resolution** discards one whole side.

## Merge conflicts

If main moved after the CR started (`outdated`), `publish` warns and the server tries a
three-way merge. Non-overlapping changes merge. Overlapping ones stop the merge, nothing
goes live, and `wikictl conflicts` lists them. Resolution is per whole page, no rebase, and
names are **reversed from git**:

> **`ours` = what is already live on main. `theirs` = the change request's work.**

So `ours` **throws away the author's edits.** Give conflicts to the user: run
`wikictl conflicts`, show both versions of each page, and ask "keep your new text" or "keep
what is already published". Then read `reference/api.md` § Merge conflicts before any call.

## When a call fails

Errors with a named cause: see the table. Errors with no cause:

1. Run once more. Change only what could matter.
2. Shrink the change to the smallest one that still fails.
3. Run the frappectl call with `--debug` (prints server messages), then stop and give the
   user the exact command and error.

| Symptom | Cause | Fix |
|---|---|---|
| `error: version_conflict` | CR changed after your tree read | Run again. The tool reads the tree fresh. |
| `no page at '…'. Under '…': …` | wrong slug | Use a listed slug, or `tree`. |
| `no group at '…'` | parent missing | Add `--parents`, or create the group. |
| `There are no changes to submit for review.` | net change is zero | Create then delete, or a pure reorder, can cancel out. |
| `PermissionError` on every write | `git_synced` space | Edit the GitHub repo. |
| `You do not have permission to review…` | no Write on the space | `cr submit` and hand off. |
| `Merge conflicts detected` | main moved | Give it to the user. Note the inversion. |
| `skipped as conflicts` from `sync` | page changed on the wiki since last sync | Show both versions. `--force` only when they agree. |
| Page shows literal markup | HTML sent | Send markdown. |
| A field does not clear | `null` is dropped | Set it to `""`. |
