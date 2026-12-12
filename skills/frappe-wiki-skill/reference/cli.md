# wikictl.py command reference

```
python3 scripts/wikictl.py [-s PROFILE] [-c CR] <command> …
```

`-s` defaults to `$WIKI_SITE`, then frappectl's default profile. `-c` defaults to
`$WIKI_CR`. Errors go to stderr, exit 1.

## Paths

A path is the slug chain below the space root.

| You write | It means |
|---|---|
| `guides/setup/install` | page `install` in group `setup` in group `guides` |
| `/buzz/guides/setup/install` | same; leading `/` and space route are dropped |
| `487291614eed` | page with this doc_key, also when staged as deleted |
| `""` | space root (for `mv`) |

A wrong path lists the slugs at the nearest level:

```
error: no page at 'guides/instal'. Under 'guides': install, faq
```

## Output format

`tree`: one node per line: slug (`/` after a group), title, `·`doc_key, flags in brackets.

```
guides/  Guides  ·560a02e25cc4
  install  Install the app  ·c06f12859217
  old  Old page  ·769998326d9d [draft-deleted]
```

Write commands print one line per op, then the new CR version:

```
create  guides/new-area
create  guides/new-area/intro
applied 2 op(s) to btd45q9sct, now v4
```

## Spaces

| Command | Does |
|---|---|
| `spaces` | List spaces: docname, route, name, flags `git-synced` / `contributions off`. |
| `space PHRASE` | Resolve docname, route or name to one space. Show your access. |

## Change requests

| Command | Does |
|---|---|
| `cr new SPACE -t TITLE` | Start a fresh CR. Prints `export WIKI_CR=…`. |
| `cr draft SPACE [-t TITLE]` | Reuse your newest Draft or Changes Requested CR, or start one. Warns if it holds changes. |
| `cr list SPACE [--status S]` | CRs in the space, newest first. |
| `cr show` | Status, outdated check, change list. |
| `cr submit` / `approve` / `withdraw` / `archive` | Move the CR to the next status. |

## Reading

| Command | Does |
|---|---|
| `tree [PATH] [-d N]` | Tree, or the part below PATH, N levels deep. |
| `cat PATH` | Page markdown as stored. |
| `diff` | CR change list. |
| `diff PATH` | Unified diff of one page against main, plus changed title, slug, publish flag. |
| `live PREFIX` | Published documents whose route starts with PREFIX (what readers see). |
| `conflicts` | Open merge conflicts. |

## Writing

Each write command sends one batch. A failure changes nothing.

`write PATH [FILE]` creates the page or replaces its content. FILE `-` (default) reads stdin.

| Option | Effect |
|---|---|
| `-t TITLE` | Title. Default: front matter `title`, then the slug as words. |
| `--parents` | Create missing parent groups. |
| `--group` | Create a group, not a page. Reads no FILE. |
| `--unpublished` | Create or set the page as unpublished. |

```bash
printf 'Short page.\n' | wikictl write guides/note - -t "A note"
```

`set PATH FIELD=VALUE …` fields: `title`, `slug`, `route`, `external_url`, `tab_icon`, and
flags `is_published`, `is_group`, `is_deleted`, `is_tab`, `is_external_link` (`1`, `0`,
`true`, `false`).

`mv PATH PARENT [-i INDEX]` moves under another group. `''` is the space root.

`rm PATH [--yes]` deletes the page and all below. Without `--yes`, only lists them. Prints
the doc_key to restore with `set KEY is_deleted=0`.

## Syncing a folder

`sync FOLDER [--at PATH] [--reorder] [-n] [--force]` makes the wiki below PATH match the folder.

```
docs/              # maps to --at PATH, which must exist
  install.md       # page "install"
  setup/           # group "setup"
    _group.md      # title and order for "setup"
    linux.md
```

Optional front matter (not sent to the wiki):

```
---
title: Install the app
order: 2
published: false
---
```

| Rule | Detail |
|---|---|
| Match | By slug: file name without `.md`, or folder name. |
| Create | Missing pages and groups. |
| Update | Content, title, publish flag, when they differ. |
| Order | New pages go in folder order. `--reorder` also moves existing pages. Items with `order` first, then the rest by name. |
| Delete | Never. Wiki-only pages are listed as "left alone". Use `rm`. |
| Protect | An item whose text, title or publish flag changed on the wiki since the last sync is skipped and listed as a conflict; its children still sync; exit 1. `--force` overwrites. |
| Preview | `-n` prints ops, sends nothing. |

Sync keeps `.wikictl-sync.json` in the folder: per CR, a hash of what it wrote for each
item. An item counts as unchanged only when the wiki still holds a trusted record's value.
Trusted: the current CR, or merged CRs (applied in merge order). Archived drafts are ignored.

The file belongs to one site and one `--at` path. The first sync to a new target has no
record, so every differing item is a conflict: compare, then `--force`. Commit the file
with the folder when others sync it too.

Sync reads every existing page. On a large subtree, sync the smallest folder that holds
your change.

## Publishing

`publish` prints the change list, and a warning if the CR is outdated. `--yes` submits,
approves and merges, skipping steps already done. On an outdated CR the server tries a
three-way merge; on conflict nothing goes live and the command points to `conflicts`. Then
it checks every added or modified page is a live document, exit 1 if not.

## Tests

`python3 -m unittest discover -s scripts/tests` (no site needed).
