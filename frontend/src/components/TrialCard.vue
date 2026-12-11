<template>
	<SidebarCard
		v-if="isTrialCardShown"
		:theme="trialNotice.theme"
		:title="trialNotice.title"
		:description="trialNotice.description"
		:dismissible="trialNotice.dismissible"
		:action="{ label: trialNotice.actionLabel, onClick: () => open('billing') }"
		@dismiss="dismissTrialCard"
	/>
</template>

<script setup>
import { SidebarCard } from 'frappe-ui';

import {
	dismissTrialCard,
	isTrialCardShown,
	loadBillingOnce,
	trialNotice,
} from '@/composables/useCloudBilling';
import { useWikiSettings } from '@/composables/useWikiSettings';

const { open } = useWikiSettings();

loadBillingOnce();
</script>
