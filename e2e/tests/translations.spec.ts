import type { APIRequestContext, Browser, Page } from '@playwright/test';
import { expect, test } from '../fixtures';
import { createDoc, deleteDoc, updateDoc } from '../helpers/frappe';
import { APP_BASE } from '../helpers/routes';

/**
 * Translations (#845).
 *
 * The sidebar used to paint before the catalog arrived on a reload, and its
 * labels stayed in English. The app now waits for the catalog, and the
 * browser caches it under a versioned URL.
 */
const SIGNED_OUT = { cookies: [], origins: [] };
const CATALOG = '**/wiki.api.get_translations*';

type TranslationDoc = { name: string };

async function signInAsSpanishUser(
	browser: Browser,
	request: APIRequestContext,
	baseURL?: string,
) {
	const stamp = Date.now();
	const email = `e2e-translations-${stamp}@example.com`;
	const password = `Translations-${stamp}!`;
	await createDoc(request, 'User', {
		email,
		first_name: 'E2E Translations',
		language: 'es',
		new_password: password,
		send_welcome_email: 0,
		roles: [{ role: 'Wiki User' }],
	});
	const context = await browser.newContext({
		baseURL,
		storageState: SIGNED_OUT,
	});
	const response = await context.request.post('/api/method/login', {
		form: { usr: email, pwd: password },
	});
	expect(response.ok()).toBeTruthy();
	return context;
}

async function translateAllSpaces(request: APIRequestContext, text: string) {
	const translation = await createDoc<TranslationDoc>(request, 'Translation', {
		language: 'es',
		source_text: 'All Spaces',
		translated_text: text,
	});
	return translation;
}

function allSpacesLink(page: Page, name: string) {
	return page.getByRole('link', { name, exact: true });
}

test('a reload paints the sidebar translated', async ({
	browser,
	baseURL,
	request,
}) => {
	const label = `Todos los espacios ${Date.now()}`;
	const translation = await translateAllSpaces(request, label);
	const context = await signInAsSpanishUser(browser, request, baseURL);
	try {
		const page = await context.newPage();
		await page.addInitScript(() => {
			new MutationObserver(() => {
				const english = [...document.querySelectorAll('a')].some(
					(link) => link.textContent?.trim() === 'All Spaces',
				);
				if (english) window.sawEnglish = true;
			}).observe(document, { childList: true, subtree: true });
		});
		// Slower than the bundle, so the sidebar would paint first if nothing waited.
		await page.route(CATALOG, async (route) => {
			await new Promise((resolve) => setTimeout(resolve, 1500));
			await route.continue();
		});

		for (const load of [() => page.goto(APP_BASE), () => page.reload()]) {
			await load();
			await expect(allSpacesLink(page, label)).toBeVisible();
			expect(await page.evaluate(() => window.sawEnglish ?? false)).toBe(false);
		}
	} finally {
		await context.close();
		await deleteDoc(request, 'Translation', translation.name);
	}
});

// `bench serve` sends no-store on every response, so this checks the URL the
// browser caches by, not the cache itself.
test('the catalog URL changes only when a translation changes', async ({
	browser,
	baseURL,
	request,
}) => {
	const stamp = Date.now();
	const translation = await translateAllSpaces(request, `Antes ${stamp}`);
	const context = await signInAsSpanishUser(browser, request, baseURL);
	const catalogUrl = (page: Page) =>
		page.evaluate(
			() =>
				performance
					.getEntriesByType('resource')
					.find((entry) => entry.name.includes('wiki.api.get_translations'))
					?.name,
		);
	try {
		const page = await context.newPage();
		await page.goto(APP_BASE);
		await expect(allSpacesLink(page, `Antes ${stamp}`)).toBeVisible();
		const first = await catalogUrl(page);

		await page.reload();
		await expect(allSpacesLink(page, `Antes ${stamp}`)).toBeVisible();
		expect(await catalogUrl(page)).toBe(first);

		await updateDoc(request, 'Translation', translation.name, {
			translated_text: `Despues ${stamp}`,
		});
		await page.reload();
		await expect(allSpacesLink(page, `Despues ${stamp}`)).toBeVisible();
		expect(await catalogUrl(page)).not.toBe(first);
	} finally {
		await context.close();
		await deleteDoc(request, 'Translation', translation.name);
	}
});

test('the app still opens when the catalog fails to load', async ({ page }) => {
	await page.route(CATALOG, (route) => route.abort());

	await page.goto(APP_BASE);

	await expect(allSpacesLink(page, 'All Spaces')).toBeVisible();
});

declare global {
	interface Window {
		sawEnglish?: boolean;
	}
}
