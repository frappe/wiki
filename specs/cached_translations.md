# Cached translations

Fixes https://github.com/frappe/wiki/issues/845.

## Why?

The SPA fetches the translation catalog after it mounts. `__()` reads `window.translatedMessages`, which is not reactive, so a label built in a `computed()` before the catalog lands stays in English. On a first visit the JS chunks come over the network and the catalog usually wins the race. On a reload the chunks come from the HTTP cache and the sidebar paints first, so it turns English.

Waiting for the catalog before mount fixes the race (#775), but the catalog is about 450 KB (130 KB gzipped) and is never cached, so every load pays for it.

## What?

Do what Frappe `develop` does for desk (frappe/frappe#38102):

- The page boot carries a translation version.
- An inline script in the page head starts the catalog fetch right away, so it downloads alongside the JS bundle.
- The catalog URL holds the version and the language, and the browser caches it for a year. A new version means a new URL.
- The app mounts only after the catalog has loaded, or failed to load.

A repeat visit reads the catalog from the disk cache, so it is translated from the first paint at almost no cost.

## How?

### Backend

- `wiki/translation.py`:
  - `get_translation_version()`: a random hash kept in Redis, created on first use.
  - `clear_translation_version()`: deletes it. Runs from the `clear_cache` hook (migrate, `bench clear-cache`) and on `Translation` `on_update` and `on_trash`.
  - `set_cache_headers()`: an `after_request` hook. It sets `Cache-Control: private, max-age=31536000` on a successful GET of `wiki.api.get_translations` that carries `v`.
- `get_boot()` adds `translations_version`.
- `wiki.api.get_translations` takes `lang`. An unknown `lang` falls back to the request language, the same as Frappe's `get_boot_translations`.

Frappe v15 has no `frappe.local.response_headers` and no `http_cache`, but every supported version runs `after_request` hooks on API responses. That keeps one code path.

The version lives in Wiki, not Frappe, because `get_translation_version()` only exists on Frappe `develop`.

### Frontend

- `index.html`: an inline head script sets `window.translationsLoaded` to a promise that fetches the catalog and stores it on `window.translatedMessages`. A failed fetch leaves an empty catalog.
- `main.js`: mounts the app once `window.translationsLoaded` settles.
- `translation.js`: no longer fetches.

## Tests

- Unit: the version changes after a `Translation` is saved. `get_translations` honours a known `lang` and ignores an unknown one. The cache header is set only for a versioned GET.
- E2E: with `get_translations` delayed, a reload paints the sidebar translated. The catalog URL stays the same across reloads and changes after a `Translation` is saved. The app still mounts in the source language when the catalog fails.
- E2E cannot check the browser cache itself. `bench serve` sets `DEV_SERVER`, and Frappe v16+ then sends `no-store` on every response. The unit tests cover the header.

## Progress

- [x] Backend
- [x] Frontend
- [x] Tests: the unit tests pass on Frappe develop and v15. Two of the three E2E tests fail on `develop` and all pass on this branch.
- [x] Timings

### Timings

Fast 3G (150 ms RTT, 1.6 Mbps), Arabic, time until the sidebar paints. The local server does not gzip, so the first visit is slow on both.

| | First visit | Reload | Reload label |
|---|---|---|---|
| `develop` | 18248 ms | 253 ms | Overview |
| This branch | 18150 ms | 251 ms | نظرة عامّة |

The catalog downloads alongside the bundle on a first visit and comes from the disk cache on a reload, so waiting for it costs nothing measurable.
