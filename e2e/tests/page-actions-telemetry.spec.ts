import type { Page } from '@playwright/test';
import { expect, test } from '../fixtures';
import type { WikiFactory } from '../helpers/factory';

const PULSE_CLIENT_URL = 'https://pulse.test/assets/pulse/js/pulse_client.js';

// Stands in for Pulse's CDN client so CI needs no network and can read back
// what the reader passed to it.
const STUB_CLIENT = `
export class PulseClient {
	constructor(options) {
		window.pulseOptions = options;
		window.pulseEvents = [];
	}
	capture(event, app, props) {
		window.pulseEvents.push({ event, app, props });
	}
}
`;

declare global {
	const readerTelemetry: Record<string, unknown>;
	interface Window {
		pulseOptions?: Record<string, unknown>;
		pulseEvents?: {
			event: string;
			app: string;
			props: Record<string, unknown>;
		}[];
	}
}

async function openReader(page: Page, wiki: WikiFactory, telemetry: object) {
	const space = await wiki.space({
		roles: [{ role: 'Guest', permission_level: 'Read' }],
		pages: [{ title: 'Telemetry Page' }],
	});
	const route = space.page('Telemetry Page').route;

	await page.route(PULSE_CLIENT_URL, (request) =>
		request.fulfill({
			contentType: 'text/javascript',
			headers: { 'Access-Control-Allow-Origin': '*' },
			body: STUB_CLIENT,
		}),
	);
	for (const endpoint of [
		'**/api/method/wiki.frappe_wiki.doctype.wiki_document.wiki_document.download_pdf?*',
		'**/api/method/wiki.api.space_pdf.download_space_pdf',
	]) {
		await page.route(endpoint, (request) =>
			request.fulfill({ contentType: 'application/pdf', body: '%PDF-1.4' }),
		);
	}

	// CI serves plain http on a non-localhost host, which has no navigator.clipboard.
	await page.addInitScript(() => {
		Object.defineProperty(navigator, 'clipboard', {
			value: { writeText: async () => {} },
		});
	});
	await page.goto(`/${route}`);
	await expect(page.locator('#wiki-page-title')).toBeVisible();

	// Overrides whatever Pulse config this site has. The binding is const, its object is not.
	await page.evaluate(
		(config) => Object.assign(readerTelemetry, config),
		telemetry,
	);

	// Keep the Ask AI links from leaving for chatgpt.com / claude.ai.
	await page.evaluate(() => {
		document.addEventListener(
			'click',
			(event) => {
				const anchor = (event.target as HTMLElement)?.closest?.(
					'a[target="_blank"]',
				);
				if (anchor) event.preventDefault();
			},
			true,
		);
	});
}

async function pickPageAction(
	page: Page,
	{ text, inMenu, closesMenu }: (typeof ACTIONS)[number],
) {
	const actions = page.getByTestId('page-actions');
	if (!inMenu) {
		await actions.getByRole('button', { name: text }).click();
		return;
	}
	const toggle = actions.getByRole('button', { name: 'More page actions' });
	if ((await toggle.getAttribute('aria-expanded')) !== 'true')
		await toggle.click();
	await expect(toggle).toHaveAttribute('aria-expanded', 'true');
	await actions.locator('a, button').filter({ hasText: text }).click();
	// Download closes the menu only once the PDF arrives, so wait it out.
	await expect(toggle).toHaveAttribute('aria-expanded', String(!closesMenu));
}

const ACTIONS = [
	{
		text: 'Download this page as a PDF',
		action: 'download',
		inMenu: true,
		closesMenu: true,
	},
	{
		text: 'Download every page as one PDF',
		action: 'download_space',
		inMenu: true,
		closesMenu: true,
	},
	{
		text: 'Copy page as Markdown',
		action: 'copy',
		inMenu: false,
		closesMenu: false,
	},
	{
		text: 'Open in ChatGPT',
		action: 'chatgpt',
		inMenu: true,
		closesMenu: false,
	},
	{ text: 'Open in Claude', action: 'claude', inMenu: true, closesMenu: false },
];

test.describe('Page actions telemetry', () => {
	test('each menu item reports page_action_used through the Pulse client', async ({
		page,
		wiki,
	}) => {
		await openReader(page, wiki, {
			enabled: true,
			client_url: PULSE_CLIENT_URL,
			host: 'https://pulse.test',
			key: 'test-key',
			site: 'wiki.test',
			user: null,
			team: 'team-test',
			app_version: '9.9.9',
		});

		for (const item of ACTIONS) {
			await pickPageAction(page, item);
			await expect
				.poll(() =>
					page.evaluate(() => window.pulseEvents?.at(-1)?.props.action),
				)
				.toBe(item.action);
		}

		const events = await page.evaluate(() => window.pulseEvents);
		expect(events).toEqual(
			ACTIONS.map(({ action }) => ({
				event: 'page_action_used',
				app: 'wiki',
				props: { action, app_version: '9.9.9' },
			})),
		);
		expect(await page.evaluate(() => window.pulseOptions)).toEqual({
			host: 'https://pulse.test',
			apiKey: 'test-key',
			site: 'wiki.test',
			user: null,
			team: 'team-test',
			enabled: true,
		});
	});

	test('loads no Pulse client when telemetry is off', async ({
		page,
		wiki,
	}) => {
		await openReader(page, wiki, { enabled: false });
		const scriptRequests: string[] = [];
		page.on('request', (request) => {
			if (request.resourceType() === 'script')
				scriptRequests.push(request.url());
		});

		for (const item of ACTIONS) {
			await pickPageAction(page, item);
		}
		await page.waitForTimeout(500);

		expect(scriptRequests).toEqual([]);
		expect(await page.evaluate(() => window.pulseEvents)).toBeUndefined();
	});
});
