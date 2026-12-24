import { expect, test } from '../fixtures';
import { createDraftAndOpenEditor } from '../helpers/wiki';

/**
 * Regression coverage for frappe/wiki#609:
 * "When copy pasting markdown text, wiki editor does not render it automatically."
 *
 * The editor's `handlePaste` (WikiEditor.vue) treats plain-text-only clipboard
 * payloads as markdown, so pasting `# Heading` or `**bold**` renders instead of
 * staying literal. When the clipboard also carries HTML (Word, Google Docs, web
 * pages) the default ProseMirror handler keeps the rich formatting untouched.
 */
test.describe('Markdown Paste (#609)', () => {
	/**
	 * Fire a real `paste` ClipboardEvent at the ProseMirror DOM node so the
	 * editor's own `handlePaste` runs — exactly the path a user's Cmd+V takes.
	 * `html` is optional; omitting it reproduces the plain-text-only clipboard
	 * that issue #609 is about.
	 */
	async function pasteIntoEditor(
		page: import('@playwright/test').Page,
		text: string,
		html?: string,
	) {
		return page.evaluate(
			({ text, html }) => {
				const dom = document.querySelector('.ProseMirror') as
					| (HTMLElement & { editor?: { getHTML: () => string } })
					| null;
				if (!dom) return { error: 'editor not found' };
				dom.focus();

				const dt = new DataTransfer();
				dt.setData('text/plain', text);
				if (html) dt.setData('text/html', html);

				dom.dispatchEvent(
					new ClipboardEvent('paste', {
						clipboardData: dt,
						bubbles: true,
						cancelable: true,
					}),
				);

				return { html: dom.editor?.getHTML() ?? dom.innerHTML };
			},
			{ text, html },
		);
	}

	test('pasting plain-text markdown renders it (headings, bold, list)', async ({
		page,
		wiki,
	}) => {
		const editor = await createDraftAndOpenEditor(
			page,
			await wiki.space(),
			`md-paste-${Date.now()}`,
		);
		await editor.click();

		const result = await pasteIntoEditor(
			page,
			'# Heading One\n\n**bold** and *italic*\n\n- item 1\n- item 2',
		);

		expect(result).not.toHaveProperty('error');
		// Before the #609 fix this stayed literal (a plain paragraph of the raw
		// markdown source); now each construct renders to real nodes.
		expect(result.html).toContain('<h1>Heading One</h1>');
		expect(result.html).toContain('<strong>bold</strong>');
		expect(result.html).toContain('<em>italic</em>');
		expect(result.html).toMatch(/<ul>.*<li>.*item 1.*<\/li>.*<li>.*item 2/s);
		// The raw markdown markers must NOT survive as literal text.
		expect(result.html).not.toContain('# Heading One');
		expect(result.html).not.toContain('**bold**');
	});

	test('pasting rich HTML keeps its formatting (does not re-parse as markdown)', async ({
		page,
		wiki,
	}) => {
		const editor = await createDraftAndOpenEditor(
			page,
			await wiki.space(),
			`md-paste-html-${Date.now()}`,
		);
		await editor.click();

		// A Google-Docs-style clipboard: both text/plain and text/html present.
		// The plain-text side carries markdown-looking asterisks that must NOT be
		// interpreted — the HTML side wins and its <strong> is preserved verbatim.
		const result = await pasteIntoEditor(
			page,
			'**not markdown**',
			'<p><strong>rich bold</strong></p>',
		);

		expect(result).not.toHaveProperty('error');
		expect(result.html).toContain('<strong>rich bold</strong>');
		expect(result.html).not.toContain('not markdown');
	});

	test('inline code keeps its asterisks and underscores when typed or pasted', async ({
		page,
		wiki,
	}) => {
		const editor = await createDraftAndOpenEditor(
			page,
			await wiki.space(),
			`code-markers-${Date.now()}`,
		);
		await editor.click();

		await page.keyboard.type(
			'Use `*.py` or `f(_a, _b)` of _`user_id`_ and `[x](https://y.com)` or [`get_doc`](https://y.com) ',
		);
		await expect(editor.locator('code')).toHaveText([
			'*.py',
			'f(_a, _b)',
			'user_id',
			'[x](https://y.com)',
			'get_doc',
		]);
		await expect(editor.locator('a')).toHaveText('get_doc');

		await pasteIntoEditor(page, '__init__', '<code>__init__</code>');
		await expect(editor.locator('code').last()).toHaveText('__init__');

		await pasteIntoEditor(
			page,
			'',
			'<div> and `a * b * c` or `f(a, **kw)`</div>',
		);
		await expect(editor.locator('code').last()).toHaveText('f(a, **kw)');
		await expect(editor.locator('code').nth(-2)).toHaveText('a * b * c');
		await expect(editor.locator('em, strong')).toHaveCount(0);

		await pasteIntoEditor(page, '', '<div> then `_id` and _really_ run</div>');
		await expect(editor.locator('code').last()).toHaveText('_id');
		await expect(editor.locator('em')).toHaveText('really');

		await page.keyboard.type(' it`s a **big** win');
		await expect(editor.locator('strong')).toHaveText('big');

		await pasteIntoEditor(page, 'Run ``a + `b`` ');
		await page.keyboard.type('or **run**');
		await expect(editor.locator('strong')).toHaveText(['big', 'run']);
	});

	test('pasted inline code keeps its link and bold', async ({ page, wiki }) => {
		const editor = await createDraftAndOpenEditor(
			page,
			await wiki.space(),
			`linked-code-${Date.now()}`,
		);
		await editor.click();

		await pasteIntoEditor(page, '[`linked`](https://example.com) **`bold`** ');
		await expect(editor.locator('a code')).toHaveText('linked');
		await expect(editor.locator('strong code')).toHaveText('bold');
	});
});
