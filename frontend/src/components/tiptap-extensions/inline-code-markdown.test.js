import assert from 'node:assert/strict';
import { test } from 'vitest';

import { getSchema } from '@tiptap/core';
import { MarkdownManager } from '@tiptap/markdown';

import { dropExcludedMarks } from './excluded-marks.js';
import { WikiLink } from './link-extension.js';
import { WikiUnderline } from './underline-extension.js';
import { wikiStarterKit } from './wiki-starterkit.js';

const extensions = [wikiStarterKit(), WikiUnderline, WikiLink];

for (const markdown of [
	'[`code`](https://example.com)',
	'**`code`**',
	'*`code`*',
	'~~`code`~~',
	'***`code`***',
	'[see `code` here](https://example.com)',
]) {
	test(`${markdown} survives a round trip through the editor`, () => {
		const manager = new MarkdownManager({ extensions });
		const doc = getSchema(extensions).nodeFromJSON(manager.parse(markdown));
		assert.equal(manager.serialize(doc.toJSON()), markdown);
	});
}

test('the editor schema keeps bold and italic input rules out of inline code', () => {
	const { marks } = getSchema(extensions);
	for (const name of ['link', 'bold', 'italic', 'strike', 'underline'])
		assert.equal(marks.code.excludes(marks[name]), true, name);
});

test('parsed linked and bold code becomes content the editor schema accepts', () => {
	const manager = new MarkdownManager({ extensions });
	const schema = getSchema(extensions);
	const parsed = manager.parse('[`a`](https://example.com) **`b`** **c**');
	assert.throws(() => schema.nodeFromJSON(parsed).check());

	const doc = schema.nodeFromJSON(dropExcludedMarks(schema, parsed));
	doc.check();
	assert.equal(manager.serialize(doc.toJSON()), '`a` `b` **c**');
});
