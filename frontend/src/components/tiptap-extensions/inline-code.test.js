import assert from 'node:assert/strict';
import { test } from 'vitest';

import { getSchema } from '@tiptap/core';
import { MarkdownManager } from '@tiptap/markdown';

import { delimitInlineCode } from './inline-code.js';
import { WikiLink } from './link-extension.js';
import { WikiUnderline } from './underline-extension.js';
import { wikiStarterKit } from './wiki-starterkit.js';

const extensions = [wikiStarterKit(), WikiUnderline, WikiLink];
const manager = new MarkdownManager({ extensions });
const schema = getSchema(extensions);

function serialize(content) {
	const doc = schema.nodeFromJSON({
		type: 'doc',
		content: [{ type: 'paragraph', content }],
	});
	doc.check();
	return manager.serialize(delimitInlineCode(doc.toJSON()));
}

for (const markdown of [
	'[`code`](https://example.com)',
	'**`code`**',
	'*`code`*',
	'~~`code`~~',
	'***`code`***',
	'[see `code` here](https://example.com)',
	'[`get`](https://example.com)`()`',
	'`List[`[`Item`](https://example.com)`]`',
	'**[`a`](https://example.com)`b`**',
	'**a *`b`* c**',
	'`a` `b`',
	'a ` ` b',
	'[**`Item`**](https://example.com)s',
	'**`a`**[b](https://example.com)',
	'[`a`](https://example.com)[`b` c](https://example.org)',
	'`a`**`b` c**',
	'``a`b`` and `` `c` ``',
]) {
	test(`${markdown} survives a round trip through the editor`, () => {
		const [paragraph] = manager.parse(markdown).content;
		assert.equal(serialize(paragraph.content), markdown);
	});
}

test('bold is dropped from code that touches a letter', () => {
	const bold = {
		type: 'text',
		text: 'Item',
		marks: [{ type: 'bold' }, { type: 'code' }],
	};
	const code = { type: 'text', text: '()', marks: [{ type: 'code' }] };
	const text = (value) => ({ type: 'text', text: value });
	assert.equal(serialize([bold, text('s here')]), '`Item`s here');
	assert.equal(serialize([text('an'), bold, code]), 'an`Item()`');
	assert.equal(serialize([text('ที่'), bold]), 'ที่`Item`');
	assert.equal(serialize([text('😀'), bold]), '😀`Item`');
	assert.equal(serialize([text('a'), { ...bold, text: ' ' }]), 'a` `');
	assert.equal(serialize([bold, text(' here')]), '**`Item`** here');
	assert.equal(serialize([{ ...bold, text: 'C:\\' }]), '`C:\\`');

	const link = { type: 'link', attrs: { href: 'https://example.com' } };
	const linked = (node) => ({ ...node, marks: [link, ...(node.marks ?? [])] });
	assert.equal(
		serialize([linked(bold), linked(text('s'))]),
		'[`Item`s](https://example.com)',
	);
});
