# Frappe Cloud Billing in Wiki Settings

Date: 2026-12-11
Status: **Implemented & verified** on wiki.localhost (Frappe develop) with Pilot's real Cloud Settings bundle and fixture billing data.

## Goal

On a Frappe Cloud v2 site, a System Manager sees their plan and trial and can
pay without leaving the wiki. Same pattern as Commera (bwhtech/commera#375),
CRM, LMS, Helpdesk and Builder.

## Semantics

- Frappe decides availability. `frappe.integrations.frappe_providers.cloud_settings.get_boot_context()`
  answers `{"enabled": false}` unless the site has Pilot credentials and the user
  is a System Manager. Wiki adds its answer to the boot as `cloud_settings`, so
  the SPA reads `window.cloud_settings`. Frappe v15 has no such module, so the
  boot answers `{"enabled": false}` there.
- Wiki Settings gets a **Billing** tab when `cloud_settings.enabled`. The tab
  mounts the real Cloud Settings billing panel inline with `@frappe/cloud-sdk`
  (`openCloudSettings({ target, panels: ['billing'] })`). The UI itself comes
  from the site's Pilot, so it follows Pilot updates without a wiki release.
- The library sidebar shows a trial card (frappe-ui `SidebarCard`) while the
  site is on a Frappe Cloud trial. Its button opens Settings on the Billing tab.
  - Active trial: gray, amber in the last 3 days. Dismissible for 24 hours.
  - Held trial (over the spending limit): amber, "Manage billing".
  - Ended trial: red, names the deletion date, not dismissible.
- The card reads `getBilling()` at most once per 6 hours (localStorage). A
  failed read is cached the same way, so a bench whose Pilot has no Central
  behind it does not retry on every page. Leaving the Billing tab reads again,
  because choosing a plan ends the trial. Opening the tab also expires the
  cache: a plan change can send the browser to Frappe Cloud's progress page,
  and then the tab never closes.
- Esc or an outside click inside a Cloud menu must close only that menu. The
  Cloud UI sets `overlay-open` on `<fc-cloud-settings>` while a menu is open, so
  Settings ignores a close request then.

## Plan (tracer bullet)

### Phase 1: Billing tab
- Boot key `cloud_settings`, with a Python test for the three cases (no Pilot,
  enabled, v15).
- `@frappe/cloud-sdk` dependency, `BillingPanel.vue`, the tab in Wiki Settings.

### Phase 2: Trial card
- `trialNotice.js` (pure, unit tested), `useCloudBilling.js` (cache and read),
  `TrialCard.vue` in the library sidebar footer.

### Phase 3: E2E
- Playwright: fake the boot and the Pilot runtime module, check the tab, the
  card states and that Esc in a Cloud menu keeps Settings open.

## Not in scope

- Other Cloud panels (domains, backups, marketplace). Add when asked.
- A trial card on mobile. Billing stays reachable from Settings there.

## Progress

- Phase 1 and 2 shipped together. `@frappe/cloud-sdk` is pinned to 0.7.1.
- Opening Settings now always lands on the asked tab. Before, reopening it
  kept the last clicked tab, so the card's button would not reach Billing.
- Checked by hand with Pilot's real in-app bundle (built from `frappe/pilot`,
  `admin/frontend/in-app-embed`) served through Playwright routes: the panel
  renders inline in light and dark, the trial card shows each state, and Esc
  in the country combobox of the billing details step closes the combobox
  first and Settings on the second press. Without the `overlay-open` guard,
  the first Esc closes Settings.
- Checked end to end on a Pilot-managed bench (`pilot -b dev-bench`) with
  Pilot's billing simulator (`scripts/cloud_settings_simulator.py`; the bench's
  `common_config.toml` also needs `[central] enabled = true`): open, ended and
  no trial, dark mode, scrolling, Esc in the country picker, and a trial
  converted through the simulated checkout.
- That run found a stale card: after the conversion, Frappe Cloud's progress
  page returns to the site root, and the card kept the cached trial for up to
  6 hours. Fixed by expiring the cache when the Billing tab opens.
- Known gap, Pilot side: the inline panel pads its header 40px from the left,
  while frappe-ui's `SettingsHeader` uses 4.4rem. The Billing title sits 30px
  left of the other tabs' titles.
