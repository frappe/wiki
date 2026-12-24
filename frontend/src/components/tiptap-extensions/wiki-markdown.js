import { Markdown } from '@tiptap/markdown';
import { Marked } from 'marked-tiptap';
import { delimitInlineCode } from './inline-code.js';

export const WIKI_MARKED_OPTIONS = { breaks: true };

const WikiMarkdown = Markdown.extend({
	onBeforeCreate() {
		this.parent();
		const { manager } = this.storage;
		const serialize = manager.serialize.bind(manager);
		manager.serialize = (doc) => serialize(delimitInlineCode(doc));
	},
});

/**
 * The Markdown extension with a `marked` instance of its own.
 *
 * Without one, @tiptap/markdown registers every custom tokenizer on the global
 * `marked` singleton, once per editor. Each page opened in the SPA mounts a
 * new editor, so the tokenizers piled up and every parse slowed down for the
 * rest of the session.
 */
export function wikiMarkdown() {
	return WikiMarkdown.configure({
		marked: new Marked(),
		markedOptions: WIKI_MARKED_OPTIONS,
	});
}
