import type { Page } from '@playwright/test';
import { expect, test } from '../fixtures';
import { APP_BASE } from '../helpers/routes';

/**
 * Frappe Cloud billing on a Frappe Cloud v2 site.
 *
 * Frappe only enables Cloud Settings on a site with Pilot credentials, and the
 * billing UI comes from that Pilot. So the boot gets a fake context, and Pilot's
 * runtime module is a stand-in with the same contract: `mountCloudSettings`
 * renders an `<fc-cloud-settings>` host into the target and marks it
 * `overlay-open` while one of its menus is open.
 */

const PILOT = 'https://pilot.e2e.test';
const BILLING_METHOD =
	/\/api\/method\/frappe\.integrations\.frappe_providers\.cloud_settings\.get_billing/;

const CONTEXT = {
	enabled: true,
	provider: 'frappe_cloud',
	site_name: 'e2e.test',
	server_url: PILOT,
	account_url: PILOT,
	bundle: {
		js: `${PILOT}/embed/cloud-settings/cloud-settings.js`,
		module: `${PILOT}/embed/cloud-settings/esm/cloud-settings.js`,
	},
};

const RUNTIME = `
let host;
let onClose;
export function mountCloudSettings(context, options) {
	host?.remove();
	onClose = options.onClose;
	host = document.createElement('fc-cloud-settings');
	host.innerHTML = '<p>Cloud billing for ' + context.site_name + '</p><button>Open plan menu</button>';
	host.querySelector('button').onclick = () => host.setAttribute('overlay-open', '');
	// After the event, so the host dialog still sees the menu open, as with the real UI.
	host.addEventListener('keydown', (event) => {
		if (event.key === 'Escape') setTimeout(() => host.removeAttribute('overlay-open'));
	});
	options.target.append(host);
}
export function closeCloudSettings() {
	host?.remove();
	host = undefined;
	onClose?.();
}
`;

type Trial = {
	state: 'Active' | 'Ended';
	days_left: number;
	deletes_on?: string | null;
	held?: boolean;
};

const activeTrial = (fields: Partial<Trial> = {}): Trial => ({
	state: 'Active',
	days_left: 10,
	deletes_on: null,
	...fields,
});

/** Makes this a Frappe Cloud v2 site whose billing answers with `billing.trial`. */
async function useCloudSite(page: Page, billing: { trial: Trial | null }) {
	// Not by rewriting the HTML: on a non-secure host such as CI's wiki.test, Chrome
	// blocks a fulfilled document from loading the app's own assets.
	await page.addInitScript((context) => {
		Object.defineProperty(window, 'cloud_settings', {
			get: () => context,
			set: () => {},
		});
	}, CONTEXT);
	await page.route(
		`${PILOT}/embed/cloud-settings/esm/cloud-settings.js`,
		(route) =>
			route.fulfill({
				body: RUNTIME,
				contentType: 'text/javascript',
				headers: { 'Access-Control-Allow-Origin': '*' },
			}),
	);
	await page.route(BILLING_METHOD, (route) =>
		route.fulfill({ json: { message: { trial: billing.trial } } }),
	);
}

const sidebar = (page: Page) => page.locator('[data-slot="sidebar"]');

test.describe('Frappe Cloud billing', () => {
	test.beforeEach(async ({ page }) => {
		await page.setViewportSize({ width: 1440, height: 900 });
	});

	test('a trial card opens Settings on the Billing tab, and choosing a plan clears it', async ({
		page,
	}) => {
		const billing = { trial: activeTrial() };
		await useCloudSite(page, billing);
		await page.goto(APP_BASE);

		await expect(
			sidebar(page).getByText('Your trial ends in 10 days'),
		).toBeVisible();
		await sidebar(page).getByRole('button', { name: 'Choose a plan' }).click();

		const dialog = page.getByRole('dialog');
		await expect(dialog.getByRole('tab', { name: 'Billing' })).toHaveAttribute(
			'aria-selected',
			'true',
		);
		await expect(dialog.getByText('Cloud billing for e2e.test')).toBeVisible();

		// Leaving the tab closes the Cloud UI, which reads the billing again.
		billing.trial = null;
		await dialog.getByRole('tab', { name: 'General', exact: true }).click();
		await expect(
			sidebar(page).getByText('Your trial ends in 10 days'),
		).toHaveCount(0);
	});

	test('a plan chosen away from the wiki clears the trial card on return', async ({
		page,
	}) => {
		const billing = { trial: activeTrial() };
		await useCloudSite(page, billing);
		await page.goto(APP_BASE);
		await sidebar(page).getByRole('button', { name: 'Choose a plan' }).click();
		await expect(page.getByText('Cloud billing for e2e.test')).toBeVisible();

		// Frappe Cloud sends the browser to its progress page while the site moves plan,
		// so the Billing tab never closes.
		billing.trial = null;
		await page.goto('/');
		await page.goto(APP_BASE);

		await expect(
			sidebar(page).getByRole('button', { name: 'New Space' }),
		).toBeVisible();
		await expect(
			sidebar(page).getByText('Your trial ends in 10 days'),
		).toHaveCount(0);
	});

	test('Esc in a Cloud menu closes only that menu', async ({ page }) => {
		await useCloudSite(page, { trial: activeTrial() });
		await page.goto(APP_BASE);
		await sidebar(page).getByRole('button', { name: 'Choose a plan' }).click();

		const dialog = page.getByRole('dialog');
		await dialog.getByRole('button', { name: 'Open plan menu' }).click();
		await page.keyboard.press('Escape');

		await expect(page.locator('fc-cloud-settings[overlay-open]')).toHaveCount(
			0,
		);
		await expect(dialog).toBeVisible();

		await page.keyboard.press('Escape');
		await expect(dialog).toBeHidden();
	});

	test('an ended trial cannot be dismissed, an active one stays dismissed', async ({
		page,
	}) => {
		const billing = { trial: activeTrial({ days_left: 2 }) };
		await useCloudSite(page, billing);
		await page.goto(APP_BASE);

		const card = sidebar(page).getByText('Your trial ends in 2 days');
		await expect(card).toBeVisible();
		await sidebar(page).getByRole('button', { name: 'Dismiss' }).click();
		await expect(card).toBeHidden();
		await page.reload();
		await expect(
			sidebar(page).getByRole('button', { name: 'New Space' }),
		).toBeVisible();
		await expect(card).toBeHidden();

		billing.trial = { state: 'Ended', days_left: 0, deletes_on: '2026-12-23' };
		await page.evaluate(() => localStorage.removeItem('wiki:cloud-billing'));
		await page.reload();
		await expect(sidebar(page).getByText('Your trial has ended')).toBeVisible();
		await expect(
			sidebar(page).getByRole('button', { name: 'Dismiss' }),
		).toHaveCount(0);
	});

	test('a site without Frappe Cloud has no Billing tab or trial card', async ({
		page,
	}) => {
		let billingReads = 0;
		await page.route(BILLING_METHOD, (route) => {
			billingReads++;
			return route.abort();
		});
		await page.goto(`${APP_BASE}?github_app_created=1`);

		const dialog = page.getByRole('dialog');
		await expect(
			dialog.getByRole('tab', { name: 'General', exact: true }),
		).toBeVisible();
		await expect(dialog.getByRole('tab', { name: 'Billing' })).toHaveCount(0);
		await expect(
			sidebar(page).getByRole('button', { name: 'Choose a plan' }),
		).toHaveCount(0);
		expect(billingReads).toBe(0);
	});
});
