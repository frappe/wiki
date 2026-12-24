import type { Page } from '@playwright/test';
import { expect, test } from '../fixtures';
import { saveEditor } from '../helpers/wiki';

const LINK = 'https://example.com/x';

async function openEditor(page: Page, url: string) {
	await page.goto(url);
	await expect(page.locator('.ProseMirror code').first()).toBeVisible({
		timeout: 15000,
	});
}

async function save(page: Page) {
	await saveEditor(page);
	await expect(page.getByText('Unsaved changes')).toHaveCount(0, {
		timeout: 10000,
	});
}

test.describe('Inline code with a link or formatting', () => {
	test('typing elsewhere on the line keeps the link and formatting', async ({
		page,
		wiki,
	}) => {
		const code = `[\`linked\`](${LINK}) **\`bold\`** *\`italic\`* ~~\`struck\`~~`;
		const space = await wiki.space({
			pages: [
				{
					title: 'Formatted Code',
					content: `${code} end\n\n| Cell |\n| --- |\n| ${code} end |`,
				},
			],
		});
		await wiki.changeRequest(space);
		const url = space.url('page', space.page('Formatted Code').name);
		await openEditor(page, url);

		for (const line of ['.ProseMirror > p', '.ProseMirror td p']) {
			await page.locator(line).first().click();
			await page.keyboard.press('End');
			await page.keyboard.type('X');
		}
		await save(page);
		await openEditor(page, url);

		for (const line of ['.ProseMirror > p', '.ProseMirror td p']) {
			const text = page.locator(line).first();
			await expect(text).toContainText('endX');
			await expect(text.locator(`a[href="${LINK}"] code`)).toHaveText('linked');
			await expect(text.locator('strong code')).toHaveText('bold');
			await expect(text.locator('em code')).toHaveText('italic');
			await expect(text.locator('s code')).toHaveText('struck');
		}
	});

	test('linked code next to plain code is saved with both', async ({
		page,
		wiki,
	}) => {
		const call = `<a href="${LINK}"><code>get</code></a><code>()</code>`;
		const space = await wiki.space({
			pages: [
				{
					title: 'Linked Call',
					content: `<table>\n<tr><th>Call</th></tr>\n<tr><td>${call}</td></tr>\n</table>\n\nend`,
				},
			],
		});
		await wiki.changeRequest(space);
		const url = space.url('page', space.page('Linked Call').name);
		await openEditor(page, url);

		await page.locator('.ProseMirror > p', { hasText: 'end' }).click();
		await page.keyboard.type('X');
		await save(page);
		await openEditor(page, url);

		const cell = page.locator('.ProseMirror td');
		await expect(cell).toHaveText('get()');
		await expect(cell.locator(`a[href="${LINK}"] code`)).toHaveText('get');
	});

	test('the text after typed bold code is not code', async ({ page, wiki }) => {
		const space = await wiki.space({
			pages: [{ title: 'Typed Code', content: '`first`\n\nend' }],
		});
		await wiki.changeRequest(space);
		await openEditor(page, space.url('page', space.page('Typed Code').name));

		await page.locator('.ProseMirror > p', { hasText: 'end' }).click();
		await page.keyboard.press('End');
		await page.keyboard.type(' **`bold`** after');

		const line = page.locator('.ProseMirror > p', { hasText: 'after' });
		await expect(line).toHaveText('end bold after');
		await expect(line.locator('strong code')).toHaveText('bold');
		await expect(line.locator('code')).toHaveCount(1);
	});
});
