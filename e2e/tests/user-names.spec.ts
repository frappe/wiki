import type { APIRequestContext, Browser } from '@playwright/test';
import { expect, test } from '../fixtures';
import { callMethod, createDoc } from '../helpers/frappe';
import { appUrl } from '../helpers/routes';

const CR_METHOD =
	'wiki.frappe_wiki.doctype.wiki_change_request.wiki_change_request';

async function seedUser(
	request: APIRequestContext,
	label: string,
	extra: Record<string, unknown> = {},
) {
	const stamp = `${label}-${Date.now().toString(36)}`;
	const email = `e2e-${stamp}@example.com`;
	const password = `Names-${stamp}!`;
	const fullName = `E2E ${label} ${stamp}`;
	const user = await createDoc<{ name: string }>(request, 'User', {
		email,
		first_name: fullName,
		new_password: password,
		send_welcome_email: 0,
		...extra,
	});
	return { id: user.name, email, password, fullName };
}

async function signIn(
	browser: Browser,
	baseURL: string | undefined,
	email: string,
	password: string,
) {
	const context = await browser.newContext({
		baseURL,
		storageState: { cookies: [], origins: [] },
	});
	const response = await context.request.post('/api/method/login', {
		form: { usr: email, pwd: password },
	});
	expect(response.ok()).toBeTruthy();
	return context;
}

test('the change requests list names people, not their user IDs', async ({
	browser,
	page,
	request,
	wiki,
}, info) => {
	const space = await wiki.space({
		allow_contributions: 1,
		roles: [{ role: 'Wiki User', permission_level: 'Read' }],
		pages: [{ title: 'Guide', content: 'First line.' }],
	});
	const author = await seedUser(request, 'Author', {
		roles: [{ role: 'Wiki User' }],
	});
	const reviewer = await seedUser(request, 'Reviewer', {
		user_type: 'System User',
		roles: [{ role: 'Wiki Manager' }],
	});

	const context = await signIn(
		browser,
		info.project.use.baseURL,
		author.email,
		author.password,
	);
	const post = async (method: string, data: Record<string, unknown>) =>
		context.request.post(`/api/method/${CR_METHOD}.${method}`, { data });
	const title = `Names ${Date.now().toString(36)}`;
	const created = await post('create_change_request', {
		wiki_space: space.name,
		title,
	});
	const { name } = (await created.json()).message;
	await post('update_cr_page', {
		name,
		doc_key: space.page('Guide').doc_key,
		fields: { content: 'First line, revised.' },
	});
	await post('submit_change_request', { name });
	await context.close();

	await callMethod(request, 'frappe.desk.form.assign_to.add', {
		doctype: 'Wiki Change Request',
		name,
		assign_to: [reviewer.id],
	});

	await page.goto(appUrl('spaces', space.name, 'change-requests', name));
	await page.getByTestId('assignee-avatars').hover();
	await expect(page.locator('[role="tooltip"]')).toHaveText(reviewer.fullName);

	await page.goto(`${appUrl('change-requests')}?tab=all`);
	const row = page.getByRole('row').filter({ hasText: title });
	await expect(row.getByText(author.fullName)).toBeVisible();
	await expect(row.getByText(author.id, { exact: true })).toHaveCount(0);

	await row.getByTestId('assignee-avatars').hover();
	await expect(page.locator('[role="tooltip"]')).toHaveText(reviewer.fullName);

	await row.getByRole('button', { name: 'Assign' }).click();
	const dialog = page.getByRole('dialog');
	await dialog.getByRole('button', { name: /Search people/ }).click();
	await page.keyboard.type(reviewer.email);
	await expect(
		page.getByRole('option', {
			name: `${reviewer.fullName} (${reviewer.email})`,
		}),
	).toBeVisible();
});

test('page settings and the review strip name the reviewer, not their user ID', async ({
	browser,
	page,
	request,
	wiki,
}, info) => {
	const feedback = 'Please add a second line.';
	const space = await wiki.space({
		allow_contributions: 1,
		roles: [{ role: 'Wiki User', permission_level: 'Read' }],
		pages: [{ title: 'Guide', content: 'First line.' }],
	});
	const author = await seedUser(request, 'Author', {
		roles: [{ role: 'Wiki User' }],
	});
	const reviewer = await seedUser(request, 'Reviewer', {
		user_type: 'System User',
		roles: [{ role: 'Wiki Manager' }],
	});
	const baseURL = info.project.use.baseURL;
	const authorContext = await signIn(
		browser,
		baseURL,
		author.email,
		author.password,
	);
	const reviewerContext = await signIn(
		browser,
		baseURL,
		reviewer.email,
		reviewer.password,
	);

	const created = await authorContext.request.post(
		`/api/method/${CR_METHOD}.create_change_request`,
		{ data: { wiki_space: space.name, title: 'Expand the guide' } },
	);
	const { name } = (await created.json()).message;
	await authorContext.request.post(`/api/method/${CR_METHOD}.update_cr_page`, {
		data: {
			name,
			doc_key: space.page('Guide').doc_key,
			fields: { content: 'First line, revised.' },
		},
	});
	await authorContext.request.post(
		`/api/method/${CR_METHOD}.submit_change_request`,
		{ data: { name } },
	);
	const requested = await reviewerContext.request.post(
		`/api/method/${CR_METHOD}.request_changes`,
		{ data: { name, comment: feedback } },
	);
	expect(requested.ok()).toBeTruthy();
	const edited = await reviewerContext.request.put(
		`/api/resource/Wiki Document/${space.page('Guide').name}`,
		{ data: { meta_description: 'Edited by the reviewer.' } },
	);
	expect(edited.ok()).toBeTruthy();

	await page.goto(space.url('page', space.page('Guide').name));
	await page
		.getByRole('button', { name: 'Page settings', exact: true })
		.click();
	const panel = page.getByTestId('page-settings-panel');
	await expect(panel.getByText(reviewer.fullName)).toBeVisible();
	await expect(panel.getByText(reviewer.id, { exact: true })).toHaveCount(0);

	const authorPage = await authorContext.newPage();
	await authorPage.goto(appUrl('spaces', space.name, 'change-requests', name));
	await authorPage.getByRole('button', { name: 'Edit change request' }).click();
	await expect(authorPage.locator('.contribution-strip')).toContainText(
		`${feedback} — ${reviewer.fullName}`,
	);

	await authorContext.close();
	await reviewerContext.close();
});
