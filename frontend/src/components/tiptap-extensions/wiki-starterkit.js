import { StarterKit } from '@tiptap/starter-kit';

const FORMATTING_IN_CODE =
	'code :is(a, b, strong, i, em, s, del, strike, u, span)';

const CODE_MARK = {
	// The bold and italic input rules skip code only while it excludes them, so the editor keeps Tiptap's default.
	excludes() {
		return this.options.keepsOuterMarks ? 'code underline' : '_';
	},

	parseHTML() {
		return [
			// A mark on part of the code would be saved as markdown inside the backticks.
			...(this.options.keepsOuterMarks
				? [{ tag: FORMATTING_IN_CODE, skip: true, priority: 60 }]
				: []),
			{ tag: 'code' },
		];
	},
};

const WikiStarterKit = StarterKit.extend({
	addExtensions() {
		const extensions = StarterKit.config.addExtensions.call(this);
		const code = extensions.find((extension) => extension.name === 'code');
		// Last keeps code the innermost mark. A low priority would too, but it runs the bold paste rule before the code one.
		return [
			...extensions.filter((extension) => extension !== code),
			code.extend(CODE_MARK),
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
