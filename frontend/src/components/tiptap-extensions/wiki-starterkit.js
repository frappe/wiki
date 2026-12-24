import { markPasteRule } from '@tiptap/core';
import { StarterKit } from '@tiptap/starter-kit';
import { CODE_PATTERN, inlineCode, skipInlineCode } from './inline-code.js';

const OVERRIDES = {
	code: inlineCode,
	bold: skipInlineCode,
	italic: skipInlineCode,
	strike: skipInlineCode,
};

const WikiStarterKit = StarterKit.extend({
	addExtensions() {
		const extensions = StarterKit.config.addExtensions
			.call(this)
			.map((extension) =>
				extension.name in OVERRIDES
					? extension.extend(OVERRIDES[extension.name])
					: extension,
			);
		// The last mark is the innermost one: `<strong><code>`, as in the reader.
		return extensions.sort((a, b) => (a.name === 'code') - (b.name === 'code'));
	},

	// Paste rules run last to first, so this one runs after the emphasis rules.
	addPasteRules() {
		return [
			markPasteRule({
				find: CODE_PATTERN,
				type: this.editor.schema.marks.code,
			}),
		];
	},
});

/**
 * StarterKit configuration for the wiki editor (WikiEditor.vue), kept apart so
 * the markdown tests build exactly what the editor builds.
 *
 * Disabled marks/nodes:
 * - codeBlock: replaced by frappe-ui's CodeBlock (lowlight highlighting,
 *   line numbers, language picker, copy button, Tab indent keymaps).
 * - link: replaced by WikiLink (Cmd+K editor, markdown round-trip).
 * - underline: replaced by WikiUnderline. StarterKit's Underline mark
 *   serializes to `++…++`, which markdown-it does not render, and it underlines
 *   every pasted link, corrupting it into `++[text](url)++`. See issue #667.
 *
 * @param {Object} [opts]
 * @param {boolean} [opts.paragraph=true] Pass false to disable StarterKit's
 *   paragraph node (WikiEditor swaps in WikiParagraph for blank-line support).
 */
export function wikiStarterKit({ paragraph = true } = {}) {
	return WikiStarterKit.configure({
		codeBlock: false,
		link: false,
		underline: false,
		...(paragraph ? {} : { paragraph: false }),
	});
}
