<template>
	<div
		v-if="users.length"
		class="flex items-center"
		:class="users.length > 1 ? 'flex-row-reverse' : ''"
		data-testid="assignee-avatars"
	>
		<Tooltip v-if="users.length === 1" :text="card(users[0]).full_name">
			<Avatar
				shape="circle"
				:image="card(users[0]).image"
				:label="card(users[0]).full_name"
				:size="size"
			/>
		</Tooltip>
		<Tooltip
			v-else
			v-for="user in reversedUsers"
			:key="user"
			:text="card(user).full_name"
		>
			<Avatar
				class="-me-1.5 transform ring-2 ring-outline-base transition hover:z-10 hover:scale-110"
				shape="circle"
				:image="card(user).image"
				:label="card(user).full_name"
				:size="size"
			/>
		</Tooltip>
	</div>
</template>

<script setup>
import { useUserCards } from '@/composables/useUserCards';
import { assignedUsers } from '@/lib/assignedUsers';
import { Avatar, Tooltip } from 'frappe-ui';
import { computed } from 'vue';

const props = defineProps({
	// Frappe's native `_assign` field — a JSON-encoded array of user ids.
	assign: { type: [String, Array], default: '' },
	size: { type: String, default: 'sm' },
});

const users = computed(() => assignedUsers(props.assign));

// Reversed + flex-row-reverse keeps the first assignee on top while preserving
// left-to-right reading order (mirrors Frappe CRM's MultipleAvatar).
const reversedUsers = computed(() => [...users.value].reverse());
const card = useUserCards(users);
</script>
