import type { Page } from '@playwright/test';
import { expect, test } from '../fixtures';
import { failMethod } from '../helpers/mock';
import { appUrl } from '../helpers/routes';

/**
 * A failed account lookup in the New Space dialog must never read as "the App
 * is not installed". Regression: a token GitHub rejected showed the install
 * prompt, which cannot fix it, and nothing offered to reconnect.
 */
const NOT_INSTALLED = 'The GitHub App is not installed on any account yet';

async function fulfillMethod(
	page: Page,
	method: string,
	status: number,
	body: object,
) {
	await page.route(`**/api/method/${method}*`, (route) =>
		route.fulfill({
			status,
			contentType: 'application/json',
			body: JSON.stringify(body),
		}),
	);
}

async function openGithubSection(page: Page) {
	await page.goto(appUrl('spaces'));
	await page.getByRole('button', { name: 'New Space' }).first().click();
	const dialog = page.getByRole('dialog', { name: 'Create Wiki Space' });
	await dialog.getByText('Synced from GitHub?').click();
	return dialog;
}

test('a rejected GitHub token leads back to Connect GitHub', async ({
	page,
}) => {
	const message =
		'GitHub no longer accepts your connection. Connect GitHub again.';
	await fulfillMethod(page, 'wiki.api.github.is_connected', 200, {
		message: true,
	});
	await fulfillMethod(page, 'wiki.api.github.my_installations', 417, {
		exc_type: 'GitHubUserTokenRejected',
		_server_messages: JSON.stringify([
			JSON.stringify({ message, indicator: 'red' }),
		]),
	});

	const dialog = await openGithubSection(page);

	await expect(
		dialog.getByRole('button', { name: 'Connect GitHub' }),
	).toBeVisible();
	await expect(dialog.getByText(message)).toBeVisible();
	await expect(dialog.getByText(NOT_INSTALLED)).toHaveCount(0);
});

test('any other failure shows the error with a way to retry', async ({
	page,
}) => {
	await fulfillMethod(page, 'wiki.api.github.is_connected', 200, {
		message: true,
	});
	await failMethod(
		page,
		'wiki.api.github.my_installations',
		'GitHub is unreachable',
	);

	const dialog = await openGithubSection(page);

	await expect(dialog.getByText('GitHub is unreachable')).toBeVisible();
	await expect(dialog.getByRole('button', { name: 'Retry' })).toBeVisible();
	await expect(dialog.getByText(NOT_INSTALLED)).toHaveCount(0);
});
