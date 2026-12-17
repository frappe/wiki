<template>
	<div
		v-if="assignees.length"
		class="flex items-center"
		:class="assignees.length > 1 ? 'flex-row-reverse' : ''"
		data-testid="assignee-avatars"
	>
		<Tooltip v-if="assignees.length === 1" :text="assignees[0].full_name">
			<Avatar
				shape="circle"
				:image="assignees[0].image"
				:label="assignees[0].full_name"
				:size="size"
			/>
		</Tooltip>
		<Tooltip
			v-else
			v-for="user in reversedUsers"
			:key="user.name"
			:text="user.full_name"
		>
			<Avatar
				class="-me-1.5 transform ring-2 ring-outline-base transition hover:z-10 hover:scale-110"
				shape="circle"
				:image="user.image"
				:label="user.full_name"
				:size="size"
			/>
		</Tooltip>
	</div>
</template>

<script setup>
import { Avatar, Tooltip } from 'frappe-ui';
import { computed } from 'vue';

const props = defineProps({
	// `{ name, full_name, image }` for each assignee, as the server sends them.
	assignees: { type: Array, default: () => [] },
	size: { type: String, default: 'sm' },
});

// Reversed + flex-row-reverse keeps the first assignee on top while preserving
// left-to-right reading order (mirrors Frappe CRM's MultipleAvatar).
const reversedUsers = computed(() => [...props.assignees].reverse());
</script>
