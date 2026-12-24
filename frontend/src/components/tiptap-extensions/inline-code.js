const EMPHASIS = ['bold', 'italic', 'strike'];

const hasMark = (node, type) =>
	(node?.marks ?? []).some((mark) => mark.type === type);

const isCode = (node) => node?.type === 'text' && hasMark(node, 'code');

/** Inline code that can also carry a link, bold, italic or strike. */
export const inlineCode = {
	// Code inside `<u>` does not come back from markdown.
	excludes: 'code underline',

	renderMarkdown(node, helpers) {
		const text = helpers.renderChildren(node.content);
		return node.attrs?.delimited ? text : `\`${text}\``;
	},
};

/** Keeps a mark's `**`, `_` or `~~` shortcuts away from inline code such as `*.py`. */
export const skipInlineCode = {
	addInputRules() {
		return this.parent().map((rule) => skipCode(rule, this.editor));
	},

	addPasteRules() {
		return this.parent().map((rule) => skipCode(rule, this.editor));
	},
};

function skipCode(rule, editor) {
	const { handler } = rule;
	rule.handler = (props) => {
		const { state, range, match } = props;
		const { code } = editor.schema.marks;
		const opening = range.from + match[0].search(/\S/);
		const start = range.from + match[0].indexOf(match.at(-1));
		const end = start + match.at(-1).length;
		const inCode = (from, to) => state.doc.rangeHasMark(from, to, code);
		if (inCode(opening, start) || inCode(end, range.to)) return null;
		const result = handler(props);
		// Without this, the text typed after "**`x`**" becomes code too.
		state.tr.removeStoredMark(code);
		return result;
	};
	return rule;
}

/**
 * Writes the backticks into the text of each code span.
 *
 * The markdown serializer keeps one code mark open across neighbours, so
 * linked code next to plain code put the link's brackets inside the backticks.
 */
export function delimitInlineCode(node) {
	if (!node?.content) return node;
	const content = node.content
		.map(dropUnclosedEmphasis)
		.reduce(joinSameCode, [])
		.map((child) =>
			isCode(child) ? delimitCode(child) : delimitInlineCode(child),
		);
	return { ...node, content };
}

function delimitCode(node) {
	const code = node.text.trim() || node.text;
	return {
		...node,
		text: node.text.replace(code, () => `\`${code}\``),
		marks: node.marks.map((mark) =>
			mark.type === 'code' ? { ...mark, attrs: { delimited: true } } : mark,
		),
	};
}

// Markdown does not close `**` between a backtick and a letter: "**`Item`**s" shows its asterisks.
function dropUnclosedEmphasis(node, index, siblings) {
	if (!isCode(node) || hasMark(node, 'link')) return node;
	const touchesLetter = (neighbour, type, edge) =>
		neighbour?.type === 'text' &&
		!isCode(neighbour) &&
		!hasMark(neighbour, type) &&
		edge.test(neighbour.text);
	const marks = node.marks.filter(
		({ type }) =>
			!EMPHASIS.includes(type) ||
			!(
				touchesLetter(siblings[index - 1], type, /[\p{L}\p{N}]$/u) ||
				touchesLetter(siblings[index + 1], type, /^[\p{L}\p{N}]/u)
			),
	);
	return { ...node, marks };
}

function joinSameCode(nodes, node) {
	const previous = nodes.at(-1);
	const same =
		isCode(node) &&
		isCode(previous) &&
		JSON.stringify(previous.marks) === JSON.stringify(node.marks);
	return same
		? [...nodes.slice(0, -1), { ...node, text: previous.text + node.text }]
		: [...nodes, node];
}
