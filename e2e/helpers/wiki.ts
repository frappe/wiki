import { type Page, expect } from '@playwright/test';
import { uniqueRoute } from './factory';
import { SPACE_URL_RE, appUrl } from './routes';

/**
 * Publish the change request currently open on the review page. The header
 * primary action is Approve-only; the combined "Approve & Merge" lives in the
 * three-dots menu and opens a confirm dialog. Waits for the merged toast.
 */
export async function publishChangeRequestFromReview(page: Page) {
	await page.getByRole('button', { name: 'More actions' }).click();
	await page.getByRole('menuitem', { name: 'Approve & Merge' }).click();
	await page
		.getByRole('dialog')
		.getByRole('button', { name: 'Approve & Merge', exact: true })
		.click();
	await expect(page.locator('text=Change request merged').first()).toBeVisible({
		timeout: 15000,
	});
}

/**
 * The sidebar footer creates a page directly; the rarer kinds (group, external
 * link, tab) sit behind the chevron beside it. Opens the right one either way.
 */
export async function clickSidebarAddOption(
	page: Page,
	option: 'New Page' | 'New Group' | 'External Link',
) {
	if (option === 'New Page') {
		await openNewPageDialog(page);
		return;
	}
	await expect(newPageButton(page)).toBeVisible({ timeout: 15000 });
	await page.locator('button[title="Add a group or link"]').click();
	await page.getByRole('menuitem', { name: option }).click();
	await expectDialog(
		page,
		option === 'New Group' ? /Create New Group/ : /External Link/,
	);
}

/**
 * The sidebar's own "New page" button, shown to anyone who can edit. Scoped to
 * the sidebar: an empty space draws a second "New page" in the content column
 * (spec 02 phase 5), so the name alone is ambiguous there. The mobile tree
 * lives in a drawer that is an aside too.
 */
export function newPageButton(page: Page) {
	return page
		.getByRole('complementary')
		.getByRole('button', { name: 'New page', exact: true })
		.first();
}

/** Row actions show only in edit mode; a space in read mode gets there through Edit. */
export async function showSidebarActions(page: Page) {
	const edit = page
		.getByRole('main')
		.getByRole('button', { name: 'Edit', exact: true });
	const draftCard = page
		.locator('aside')
		.getByRole('button', { name: 'More actions' });
	await expect(edit.or(draftCard)).toBeVisible({ timeout: 15000 });
	if (await edit.isVisible()) await editPage(page);
}

/** Start creating a page from the sidebar. Leaves the create dialog open. */
export async function openNewPageDialog(page: Page) {
	await expect(newPageButton(page)).toBeVisible({ timeout: 15000 });
	await newPageButton(page).click();
	await expectDialog(page, /Create New (Page|Group)/);
}

/** Click the page header's Edit and wait for the editor to take focus. */
export async function editPage(page: Page) {
	await page
		.getByRole('main')
		.getByRole('button', { name: 'Edit', exact: true })
		.click();
	// The editor shows before its deferred autofocus runs; keys typed in between are lost.
	await expect(
		page.locator('.ProseMirror[contenteditable="true"]'),
	).toBeFocused({ timeout: 15000 });
}

/** Pick an item from a page's row menu in the sidebar tree. */
export async function openTreeRowMenuItem(
	page: Page,
	title: string,
	item: string,
) {
	await showSidebarActions(page);
	const row = page
		.locator('aside [role="treeitem"]', { hasText: title })
		.first();
	await row.hover();
	await row.locator('> div').first().locator('button').last().click();
	await page.getByRole('menuitem', { name: item }).click();
}

/** Read-mode actions start a change request first, so their dialog can take a moment. */
async function expectDialog(page: Page, title: RegExp) {
	await expect(page.getByRole('dialog').filter({ hasText: title })).toBeVisible(
		{ timeout: 15000 },
	);
}

/**
 * Build a space through the app's own New Space dialog, and hand it to the
 * factory so it is torn down with the test.
 *
 * Most specs should take a space from the factory instead — it is a couple of
 * requests rather than a browser round-trip. This exists for the specs whose
 * subject *is* the app's own create path, or which need the draft store
 * hydrated exactly the way the app hydrates it.
 */
export async function createSpaceViaDialog(
	page: Page,
	wiki: { adopt(spaceName: string): void },
	label = 'space',
) {
	const route = uniqueRoute(label);

	await page.goto(appUrl('spaces'));
	await page.waitForLoadState('networkidle');
	await page.getByRole('button', { name: 'New Space' }).click();
	await page.waitForSelector('[role="dialog"]', { state: 'visible' });
	await page.getByLabel('Space Name').fill(route);
	await page.getByLabel('Route').fill(route);
	await page
		.getByRole('dialog')
		.getByRole('button', { name: 'Create' })
		.click();
	await page.waitForLoadState('networkidle');
	await expect(page).toHaveURL(SPACE_URL_RE);

	const spaceUrl = page.url();
	const spaceId = spaceUrl.split('/spaces/')[1].split(/[/?#]/)[0];
	wiki.adopt(spaceId);
	return { spaceId, spaceUrl, route };
}

/**
 * Create a page in `space` through the sidebar and open it in the editor.
 *
 * Every editor spec used to open with "click whatever space is listed first",
 * which grew that space's tree on every run and left the pages behind. Seeding
 * a space from the factory and authoring into it keeps the tree at one item and
 * lets one space delete take the draft away again.
 *
 * A created page lands on the draft route, which can render before the
 * change-request overlay is readable — locally that is queue lag rather than a
 * product bug, and one reload settles it.
 */
export async function createDraftAndOpenEditor(
	page: Page,
	space: { url(...segments: string[]): string },
	title: string,
	options: { waitForEditorApi?: boolean } = {},
) {
	await page.goto(space.url());
	await page.waitForLoadState('networkidle');

	await openNewPageDialog(page);
	await page.getByLabel('Title').fill(title);
	await page.getByRole('dialog').getByRole('button', { name: 'Save' }).click();
	// Save starts the change request first, so the draft route can take a moment.
	await page.waitForURL(/\/draft\//, { timeout: 15000 });

	const editor = page.locator('.ProseMirror').first();
	for (let attempt = 0; attempt < 3; attempt++) {
		const shown = await editor
			.waitFor({ state: 'visible', timeout: 5000 })
			.then(() => true)
			.catch(() => false);
		if (shown) break;
		await page.reload();
		await page.waitForLoadState('networkidle');
		await page
			.locator('aside')
			.getByText(title, { exact: false })
			.first()
			.click();
	}
	await expect(editor).toBeVisible({ timeout: 10000 });

	// The editor publishes its command API on the window once mounted; specs
	// that drive it through page.evaluate need that to have happened.
	if (options.waitForEditorApi !== false) {
		await page.waitForFunction(
			() => (window as { wikiEditor?: unknown }).wikiEditor !== undefined,
			{ timeout: 10000 },
		);
	}
	return editor;
}

/**
 * Wiki Space document interface.
 */
export interface WikiSpace {
	name: string;
	space_name: string;
	route: string;
	is_published?: boolean;
	creation?: string;
	modified?: string;
}

/**
 * Wiki Document interface.
 */
export interface WikiDocument {
	name: string;
	title: string;
	route: string;
	doc_key?: string;
	content?: string;
	wiki_space?: string;
	parent_wiki_document?: string;
	is_group?: boolean;
	is_published?: boolean;
	sort_order?: number;
	creation?: string;
	modified?: string;
}

/**
 * Generate a unique title for test wiki documents.
 */
export function generateWikiTitle(prefix = 'Test Page'): string {
	const timestamp = Date.now();
	const random = Math.random().toString(36).substring(2, 8);
	return `${prefix} ${timestamp}-${random}`;
}

/** Wait until the server has the pages created in the sidebar. */
export async function waitForPageCreated(page: Page) {
	await page.waitForFunction(() => {
		const store = (
			window as unknown as {
				__draftStore?: { pending: { type: string }[] };
			}
		).__draftStore;
		return store && !store.pending.some((m) => m.type === 'create_node');
	});
}

/** The doc key of the draft open in the editor, once the server has the page. */
export async function currentDraftDocKey(page: Page): Promise<string> {
	await page.waitForURL(/\/draft\/[^/?#]+/, { timeout: 15000 });
	await waitForPageCreated(page);
	const match = page.url().match(/\/draft\/([^/?#]+)/);
	return decodeURIComponent(match?.[1] ?? '');
}

/**
 * Flush the open editor's buffer.
 *
 * The editor header has no Save button — autosave owns the save path and the
 * dirty dot on the title reports it — so a spec that needs the buffer on the
 * server presses the manual-flush shortcut instead of waiting for autosave.
 * Clicking the body first puts focus inside the editor, which is where the
 * shortcut is bound.
 */
export async function saveEditor(page: Page) {
	await page.locator('.ProseMirror').first().click();
	await page.keyboard.press('ControlOrMeta+s');
}

/**
 * The sidebar's sync alert only speaks when something is in flight or wrong;
 * a settled draft shows nothing at all. "Saved" is therefore the absence of
 * the alert, not a label to wait for.
 */
export async function expectSyncSettled(page: Page, timeout = 5000) {
	await expect(page.getByTestId('sync-state-alert')).toBeHidden({ timeout });
}
