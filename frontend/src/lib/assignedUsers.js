// Frappe's `_assign` field: a JSON array of user IDs, or an array already parsed.
export function assignedUsers(assign) {
	if (Array.isArray(assign)) return assign;
	try {
		const parsed = JSON.parse(assign || '[]');
		return Array.isArray(parsed) ? parsed : [];
	} catch {
		return [];
	}
}
