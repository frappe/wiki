const EMPHASIS = ['bold', 'italic', 'strike'];

const CODE_PATTERN = /(?<!`)`([^`]+)`(?!`)/g;

const OPEN_CODE = /(?<![\p{L}\p{N}`])`[^`]*$/u;

const hasMark = (node, type) =>
	(node?.marks ?? []).some((mark) => mark.type === type);

const isCode = (node) => node?.type === 'text' && hasMark(node, 'code');

/** Inline code that can also carry a link, bold, italic or strike. */
export const inlineCode = {
	// After bold, italic and strike: `<strong><code>`, and their paste rules see the backticks.
	priority: 50,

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
		return this.parent().map((rule) =>
			skipOpenCode(skipCode(rule, this.editor)),
		);
	},

	addPasteRules() {
		return this.parent().map((rule) =>
			skipBackticks(skipCode(rule, this.editor)),
		);
	},
};

/** Leaves typed markers alone while the code around them is not closed yet. */
export function skipOpenCode(rule) {
	const { handler } = rule;
	rule.handler = (props) => {
		const { state, range, match } = props;
		const open = match.input.search(OPEN_CODE);
		const start = range.from + open - match.index;
		const { code } = state.schema.marks;
		if (open < 0 || state.doc.rangeHasMark(start, start + 1, code))
			handler(props);
	};
	return rule;
}

function skipBackticks(rule) {
	const { find } = rule;
	rule.find = (pasted) => {
		const masked = pasted.replace(CODE_PATTERN, (code) =>
			'x'.repeat(code.length),
		);
		return [...masked.matchAll(find)].map((match) => ({
			index: match.index,
			text: match[0],
			replaceWith: match.at(-1),
		}));
	};
	return rule;
}

function skipCode(rule, editor) {
	const { handler } = rule;
	rule.handler = (props) => {
		const { state, range, match } = props;
		const { code } = editor.schema.marks;
		const opening = range.from + match[0].search(/\S/);
		const start = range.from + match[0].indexOf(match.at(-1));
		const end = start + match.at(-1).length;
		const inCode = (from, to) => state.doc.rangeHasMark(from, to, code);
		if (inCode(opening, start) || inCode(end, range.to)) return;
		handler(props);
		// Without this, the text typed after "**`x`**" becomes code too.
		state.tr.removeStoredMark(code);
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
		.map((child, index) =>
			isCode(child) ? delimitCode(child, index) : delimitInlineCode(child),
		);
	return { ...node, content };
}

function delimitCode(node, index) {
	const code = node.text.trim() || node.text;
	const runs = code.match(/`+/g) ?? [];
	const fence = '`'.repeat(Math.max(0, ...runs.map((run) => run.length)) + 1);
	const pad = /^`|`$/.test(code) ? ' ' : '';
	// The serializer merges neighbours whose code marks have equal attrs.
	const attrs = { delimited: `code-${index}` };
	return {
		...node,
		text: node.text.replace(code, () => fence + pad + code + pad + fence),
		marks: node.marks.map((mark) =>
			mark.type === 'code' ? { ...mark, attrs } : mark,
		),
	};
}

// The editor's markdown parser also misreads `**` after an emoji, hence the last range.
const LETTER_BEFORE = /([^\s\p{P}\p{S}]|[\u{10000}-\u{10FFFF}])$/u;

// Markdown does not close `**` between a backtick and a letter: "**`Item`**s" shows its asterisks.
function dropUnclosedEmphasis(node, index, siblings) {
	if (!isCode(node)) return node;
	const touching = [
		/^(\S|\s+$)/.test(node.text) &&
			letterBeside(node, siblings[index - 1], LETTER_BEFORE),
		/(\S|^\s+)$/.test(node.text) &&
			letterBeside(node, siblings[index + 1], /^[^\s\p{P}\p{S}]/u),
	].filter(Boolean);
	// The editor's markdown parser misreads `**` around code such as `C:\`.
	const misread = node.text.endsWith('\\');
	const marks = node.marks.filter(
		({ type }) =>
			!EMPHASIS.includes(type) ||
			(!misread && touching.every((neighbour) => hasMark(neighbour, type))),
	);
	return { ...node, marks };
}

/** The neighbour, if no `[`, `)` or `<u>` separates its letter from the code. */
function letterBeside(code, neighbour, edge) {
	const link = (node) =>
		JSON.stringify(node.marks?.find(({ type }) => type === 'link'));
	const touches =
		neighbour?.type === 'text' &&
		edge.test(neighbour.text) &&
		!isCode(neighbour) &&
		!hasMark(neighbour, 'underline') &&
		link(neighbour) === link(code);
	return touches ? neighbour : null;
}

function joinSameCode(nodes, node) {
	const previous = nodes.at(-1);
	const same =
		isCode(node) &&
		isCode(previous) &&
		JSON.stringify(previous.marks) === JSON.stringify(node.marks);
	if (same) nodes.pop();
	nodes.push(same ? { ...node, text: previous.text + node.text } : node);
	return nodes;
}
