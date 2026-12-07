import type { Page } from '@playwright/test';
import { expect, test } from '../fixtures';
import type { WikiFactory } from '../helpers/factory';

/**
 * CI has no server-side Chromium, so the PDF bytes are mocked. The polling
 * flow, the menu state and the download itself are real.
 */
const ENDPOINT = '**/api/method/wiki.api.space_pdf.download_space_pdf';

async function openReader(page: Page, wiki: WikiFactory) {
	const space = await wiki.space({
		roles: [{ role: 'Guest', permission_level: 'Read' }],
		pages: [
			{ title: 'Space PDF Intro' },
			{
				title: 'Space PDF Guide',
				is_group: true,
				children: [{ title: 'Space PDF Setup' }],
			},
		],
	});
	await page.goto(`/${space.page('Space PDF Setup').route}`);
	await expect(page.locator('#wiki-page-title')).toBeVisible();
	return space;
}

async function clickDownloadSpace(page: Page) {
	const actions = page.getByTestId('page-actions');
	await actions.getByRole('button', { name: 'More page actions' }).click();
	const item = actions
		.locator('button')
		.filter({ hasText: 'Download every page as one PDF' });
	await item.click();
	return item;
}

test.describe('Download space as PDF', () => {
	test('polls while the PDF builds, then downloads it', async ({
		page,
		wiki,
	}) => {
		const space = await openReader(page, wiki);
		let calls = 0;
		await page.route(ENDPOINT, (request) => {
			calls += 1;
			if (calls < 3) {
				return request.fulfill({
					status: 202,
					contentType: 'application/json',
					body: JSON.stringify({ message: { status: 'building' } }),
				});
			}
			return request.fulfill({
				contentType: 'application/pdf',
				body: '%PDF-1.4',
			});
		});

		const download = page.waitForEvent('download');
		const item = await clickDownloadSpace(page);
		await expect(item).toContainText('Preparing…');

		expect((await download).suggestedFilename()).toBe(`${space.route}.pdf`);
		expect(calls).toBe(3);
		await expect(
			page
				.getByTestId('page-actions')
				.getByRole('button', { name: 'More page actions' }),
		).toHaveAttribute('aria-expanded', 'false');
	});

	test('tells the reader when the PDF cannot be built', async ({
		page,
		wiki,
	}) => {
		await openReader(page, wiki);
		await page.route(ENDPOINT, (request) =>
			request.fulfill({
				status: 417,
				contentType: 'application/json',
				body: '{}',
			}),
		);

		await clickDownloadSpace(page);

		const item = page
			.getByTestId('page-actions')
			.locator('button')
			.filter({ hasText: 'Download space' });
		await expect(item).toContainText('Download failed. Try again.');
		await expect(item).toBeEnabled();
		await expect(
			page
				.getByTestId('page-actions')
				.getByRole('button', { name: 'More page actions' }),
		).toHaveAttribute('aria-expanded', 'true');
	});

	test('the endpoint queues a build for a guest', async ({
		playwright,
		wiki,
		baseURL,
	}) => {
		const space = await wiki.space({
			roles: [{ role: 'Guest', permission_level: 'Read' }],
			pages: [{ title: 'Space PDF Queued' }],
		});
		const guest = await playwright.request.newContext({
			baseURL,
			storageState: { cookies: [], origins: [] },
		});

		const response = await guest.post(
			'/api/method/wiki.api.space_pdf.download_space_pdf',
			{ data: { space: space.name } },
		);

		// 202 while the build is queued; 200 if a worker with a renderer was faster.
		expect([200, 202]).toContain(response.status());
		await guest.dispose();
	});
});
