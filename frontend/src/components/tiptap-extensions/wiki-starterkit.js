import { StarterKit } from '@tiptap/starter-kit';

const CODE_MARK = {
	// Keeps code the innermost mark, or italic code is saved with its asterisks inside the backticks.
	priority: 50,

	// The bold and italic input rules skip code only while it excludes them, so the editor keeps Tiptap's default.
	excludes() {
		return this.options.keepsOuterMarks ? 'code underline' : '_';
	},

	parseHTML() {
		return [
			// A mark on part of the code would be saved as markdown inside the backticks.
			...(this.options.keepsOuterMarks
				? [{ tag: 'code :not(br, img)', skip: true, priority: 60 }]
				: []),
			{ tag: 'code' },
		];
	},
};

const WikiStarterKit = StarterKit.extend({
	addExtensions() {
		return StarterKit.config.addExtensions
			.call(this)
			.map((extension) =>
				extension.name === 'code' ? extension.extend(CODE_MARK) : extension,
			);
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
