import { createResource } from 'frappe-ui';
import { reactive, toValue, watch } from 'vue';

// User IDs are random hashes since Frappe v17, so the UI shows names from here.
const cards = reactive({});
const requested = new Set();
const EMPTY = Object.freeze({ full_name: '', image: null });

async function load(ids) {
	const missing = [...new Set(ids)].filter((id) => id && !requested.has(id));
	if (!missing.length) return;
	for (const id of missing) requested.add(id);
	try {
		const found = await createResource({
			url: 'wiki.api.get_user_cards',
			params: { users: missing },
		}).fetch();
		Object.assign(cards, found);
	} catch {
		for (const id of missing) requested.delete(id);
	}
}

export function useUserCards(ids) {
	watch(() => toValue(ids) || [], load, { immediate: true });
	return (id) => cards[id] || EMPTY;
}
