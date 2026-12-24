import { Mark } from '@tiptap/pm/model';

// Parsed markdown can hold linked or bold code, which the editor schema forbids and `insertContent` rejects with an error.
export function dropExcludedMarks(schema, node) {
	const result = { ...node };
	if (node.marks) {
		result.marks = node.marks
			.reduce(
				(kept, mark) => schema.markFromJSON(mark).addToSet(kept),
				Mark.none,
			)
			.map((mark) => mark.toJSON());
	}
	if (node.content) {
		result.content = node.content.map((child) =>
			dropExcludedMarks(schema, child),
		);
	}
	return result;
}
