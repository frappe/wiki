import type { APIRequestContext, Browser, Locator } from '@playwright/test';
import { expect, test } from '../fixtures';
import { callMethod, createDoc, getList } from '../helpers/frappe';

/**
 * Right-to-left layout (#848).
 *
 * The request language sets `<html lang dir>` on the public reader and the
 * app. An Arabic reader gets a mirrored page whose code still reads left to
 * right; an English one keeps the left-to-right layout.
 */
const CONTENT = 'مرحبا بكم في الويكي.\n\n```python\nprint("hello")\n```\n';
// browser.newContext() inherits the project's signed-in storageState.
const SIGNED_OUT = { cookies: [], origins: [] };

async function signInAsArabicUser(
	browser: Browser,
	request: APIRequestContext,
	baseURL?: string,
) {
	const stamp = Date.now();
	const email = `e2e-rtl-${stamp}@example.com`;
	const password = `Rtl-${stamp}!`;
	await createDoc(request, 'User', {
		email,
		first_name: 'E2E RTL',
		language: 'ar',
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

/** Where each word starts on screen, so a test can see the order a reader sees. */
async function wordLefts(locator: Locator, words: string[]) {
	return locator.evaluate((element, wanted) => {
		const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
		const lefts: Record<string, number> = {};
		for (let node = walker.nextNode(); node; node = walker.nextNode()) {
			for (const word of wanted) {
				const start = node.textContent?.indexOf(word) ?? -1;
				if (start < 0 || word in lefts) continue;
				const range = document.createRange();
				range.setStart(node, start);
				range.setEnd(node, start + word.length);
				lefts[word] = range.getBoundingClientRect().left;
			}
		}
		return wanted.map((word) => lefts[word]);
	}, words);
}

async function expectReadsLeftToRight(
	locator: Locator,
	first: string,
	second: string,
) {
	await expect(locator).toContainText(second);
	const [firstLeft, secondLeft] = await wordLefts(locator, [first, second]);
	expect(firstLeft, `"${first}" comes before "${second}"`).toBeLessThan(
		secondLeft,
	);
}

test('an Arabic user reads English names with numbers in their written order', async ({
	browser,
	baseURL,
	request,
	wiki,
}) => {
	const stamp = Date.now().toString(36);
	const spaceName = `12 Guides ${stamp}`;
	const space = await wiki.space({
		space_name: spaceName,
		pages: [
			{ title: '3 Steps', content: 'Short page.' },
			{ title: 'دليل المستخدم', content: 'مرحبا' },
			{
				title: '2 Parts',
				is_group: true,
				children: [{ title: '4 Notes', content: 'Short page.' }],
			},
		],
	});
	const crMethod =
		'wiki.frappe_wiki.doctype.wiki_change_request.wiki_change_request';
	const changeRequest = await wiki.changeRequest(space, '5 Fixes');
	await callMethod(request, `${crMethod}.update_cr_page`, {
		name: changeRequest.name,
		doc_key: space.page('3 Steps').doc_key,
		fields: { content: 'Changed page.' },
	});
	await callMethod(request, `${crMethod}.submit_change_request`, {
		name: changeRequest.name,
	});

	const context = await signInAsArabicUser(browser, request, baseURL);
	const page = await context.newPage();
	await page.setViewportSize({ width: 1440, height: 900 });

	await page.goto('/wiki-app/spaces');
	const card = page
		.locator(`a[href="${space.url()}"]`)
		.filter({ has: page.locator('.font-mono') });
	await expectReadsLeftToRight(card, '12', 'Guides');
	const countLine = card
		.locator('span[dir="auto"]')
		.filter({ has: page.locator('.font-mono') });
	const pageCount = (await countLine.locator('.font-mono').innerText()).trim();
	await expectReadsLeftToRight(countLine, pageCount, 'pages');

	await page.goto(space.url('page', space.page('4 Notes').name));
	const tree = page.locator('aside [role="treeitem"]');
	const treeRow = tree.filter({ hasText: '3 Steps' });
	await expectReadsLeftToRight(treeRow, '3', 'Steps');
	await expectReadsLeftToRight(
		page.getByRole('main').getByRole('link', { name: '2 Parts' }),
		'2',
		'Parts',
	);
	await expectReadsLeftToRight(
		page.getByTestId('page-meta-line'),
		'1',
		'min read',
	);
	const title = page.getByPlaceholder('Page title');
	await expect(title).toHaveValue('4 Notes');
	await expect(title).toHaveCSS('unicode-bidi', 'plaintext');
	await expect(title).toHaveCSS('text-align', 'right');

	// Arabic still runs right to left, and English stays on the mirrored edge.
	const arabicRow = tree.filter({ hasText: 'دليل المستخدم' });
	const [firstWord, secondWord] = await wordLefts(arabicRow, [
		'دليل',
		'المستخدم',
	]);
	expect(firstWord).toBeGreaterThan(secondWord);
	const rowBox = await treeRow.boundingBox();
	const [stepsLeft] = await wordLefts(treeRow, ['Steps']);
	expect(rowBox && stepsLeft > rowBox.x + rowBox.width / 2).toBe(true);

	await page.getByRole('button', { name: /open on this page/ }).click();
	await expectReadsLeftToRight(
		page.getByTestId('change-requests-panel').getByRole('link', {
			name: /5 Fixes/,
		}),
		'5',
		'Fixes',
	);

	await page.goto(space.url('change-requests', changeRequest.name));
	await expectReadsLeftToRight(
		page.getByRole('heading', { level: 1, name: '5 Fixes' }),
		'5',
		'Fixes',
	);
	await context.close();
});

test('an Arabic user reads an untranslated sentence with its period last', async ({
	browser,
	baseURL,
	request,
	wiki,
}) => {
	const space = await wiki.space();
	const context = await signInAsArabicUser(browser, request, baseURL);
	const page = await context.newPage();

	await page.goto(space.url());

	await expectReadsLeftToRight(
		page.getByText("This space doesn't have any pages yet."),
		'This',
		'.',
	);
	await context.close();
});

test('an Arabic guest reads a right-to-left page', async ({
	browser,
	baseURL,
	wiki,
}) => {
	const space = await wiki.space({
		roles: [{ role: 'Guest', permission_level: 'Read' }],
		pages: [{ title: 'Start', content: CONTENT }],
	});
	const context = await browser.newContext({
		baseURL,
		locale: 'ar',
		storageState: SIGNED_OUT,
	});
	const page = await context.newPage();
	await page.setViewportSize({ width: 1280, height: 900 });

	await page.goto(`/${space.page('Start').route}`);

	await expect(page.locator('html')).toHaveAttribute('lang', 'ar');
	await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
	await expect(page.locator('.wiki-rendered pre')).toHaveCSS(
		'direction',
		'ltr',
	);
	const sidebar = await page.locator('.wiki-sidebar').boundingBox();
	const content = await page.locator('.wiki-rendered').boundingBox();
	// The sidebar sits on the right of the content.
	expect(sidebar && content && sidebar.x > content.x).toBe(true);
	// The toggle's hover strip spans the full height, so on the wrong side it covers page actions.
	const toggle = await page.locator('.wiki-sidebar-toggle').boundingBox();
	expect(toggle && sidebar && toggle.x + toggle.width > sidebar.x).toBe(true);
	await context.close();
});

test('an Arabic user edits in a right-to-left app', async ({
	browser,
	baseURL,
	request,
	wiki,
}) => {
	const space = await wiki.space({
		pages: [{ title: 'Start', content: CONTENT }],
	});
	const context = await signInAsArabicUser(browser, request, baseURL);
	const page = await context.newPage();
	await page.setViewportSize({ width: 1280, height: 900 });

	await page.goto(space.url('page', space.page('Start').name));

	await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
	const content = page.locator('.wiki-rendered').first();
	await expect(content).toContainText('مرحبا');
	// reka-ui's ScrollArea wraps the editor and defaults to ltr without a ConfigProvider.
	await expect(content).toHaveCSS('direction', 'rtl');
	await expect(content.locator('pre')).toHaveCSS('direction', 'ltr');

	await page.goto(`${space.url('page', space.page('Start').name)}?edit=1`);
	await expect
		.poll(async () => {
			const [changeRequest] = await getList<{ title: string }>(
				request,
				'Wiki Change Request',
				{ fields: ['title'], filters: { wiki_space: space.name } },
			);
			return changeRequest?.title;
		})
		.toMatch(/^Edit Start in [^\u200E]+$/);
	await context.close();
});

test('an English reader keeps the left-to-right layout', async ({
	page,
	wiki,
}) => {
	const space = await wiki.space({
		pages: [{ title: 'Start', content: CONTENT }],
	});

	await page.goto(space.url('page', space.page('Start').name));

	await expect(page.locator('html')).toHaveAttribute('dir', 'ltr');
	await expect(page.locator('.wiki-rendered').first()).toHaveCSS(
		'direction',
		'ltr',
	);
});

test('a long Arabic space name keeps its letters whole and still truncates', async ({
	browser,
	baseURL,
	request,
	wiki,
}) => {
	const spaceName = `إِلْغَاءُ دَلِيلِ المُسْتَخْدِمِ وَالإِعْدَادَاتِ الطَّوِيلَةِ ${Date.now().toString(36)}`;
	await wiki.space({ space_name: spaceName });
	const context = await signInAsArabicUser(browser, request, baseURL);
	const page = await context.newPage();
	await page.setViewportSize({ width: 1280, height: 900 });

	await page.goto('/wiki-app');

	const label = page
		.locator('[data-slot="sidebar"]')
		.getByRole('link', { name: spaceName })
		.locator('.truncate');
	// Arabic fallback fonts reach past the 1.15 line box, so only the inline axis may clip (#1024).
	await expect(label).toHaveCSS('overflow-x', 'clip');
	await expect(label).toHaveCSS('overflow-y', 'visible');
	await expect(label).toHaveCSS('text-overflow', 'ellipsis');
	const fit = await label.evaluate((element) => {
		const box = element.getBoundingClientRect();
		const row = element.closest('a')?.getBoundingClientRect();
		const text = document.createRange();
		text.selectNodeContents(element);
		return {
			insideRow: !!row && box.left >= row.left && box.right <= row.right,
			truncated:
				box.width > 0 && text.getBoundingClientRect().width > box.width,
		};
	});
	expect(fit).toEqual({ insideRow: true, truncated: true });
	await context.close();
});

test('RTL Mermaid labels and previous/next arrows survive reader navigation', async ({
	browser,
	baseURL,
	wiki,
}) => {
	const diagram =
		'```mermaid\nflowchart TD\n  A["07:00: إجازات تبدأ اليوم"] --> B["دوام اليوم:"]\n```\n';
	const space = await wiki.space({
		roles: [{ role: 'Guest', permission_level: 'Read' }],
		pages: [
			{ title: 'Start', content: diagram },
			{ title: 'Middle', content: `${diagram}\n${CONTENT}` },
			{ title: 'End', content: diagram },
		],
	});
	const context = await browser.newContext({
		baseURL,
		locale: 'ar',
		storageState: SIGNED_OUT,
	});
	const page = await context.newPage();
	await page.goto(`/${space.page('Start').route}`);
	const nav = page.locator('#wiki-nav-buttons');
	const expectArrowsFlipped = async () => {
		for (const svg of await nav.locator('a > svg').all()) {
			await expect(svg).toHaveCSS('scale', '-1 1');
		}
	};
	await expect(page.locator('.mermaid svg text').first()).toHaveCSS(
		'direction',
		'rtl',
	);
	await expect(nav.locator('a > svg')).toHaveCount(1);
	await expectArrowsFlipped();
	await page.evaluate(() => {
		document.body.dataset.rtlNavigationProbe = 'same-document';
	});
	await nav.getByRole('link', { name: 'Middle' }).click();
	await expect(page).toHaveURL(new RegExp(`/${space.page('Middle').route}$`));
	await expect(page.locator('body')).toHaveAttribute(
		'data-rtl-navigation-probe',
		'same-document',
	);
	await expect(nav.locator('a > svg')).toHaveCount(2);
	await expectArrowsFlipped();
	await expect(page.locator('.mermaid svg text').first()).toHaveCSS(
		'direction',
		'rtl',
	);
	const lastLabel = page.locator('.mermaid svg .pele-node[data-id="B"] text');
	const colonOnLeft = await lastLabel.evaluate((el) => {
		const text = el as SVGTextElement;
		const colon = text.textContent?.indexOf(':') ?? -1;
		return (
			colon > 0 &&
			text.getStartPositionOfChar(colon).x < text.getStartPositionOfChar(0).x
		);
	});
	expect(colonOnLeft).toBe(true);
	await expect(
		page.locator('.wiki-rendered pre:not(.mermaid)').first(),
	).toHaveCSS('direction', 'ltr');
	await context.close();
});
