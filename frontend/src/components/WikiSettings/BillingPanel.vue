<template>
	<ErrorMessage v-if="error" class="p-6" :message="error" />
	<!-- The Cloud UI's host is `height: 100%` and scrolls inside itself, so this
	     box takes the panel's full height, not its content's. -->
	<div v-else ref="target" class="min-h-0 flex-1" />
</template>

<script setup>
import { closeCloudSettings, openCloudSettings } from '@frappe/cloud-sdk';
import { ErrorMessage } from 'frappe-ui';
import { onMounted, onUnmounted, ref } from 'vue';

import {
	cloudContext,
	expireBilling,
	refreshBilling,
} from '@/composables/useCloudBilling';

const target = ref(null);
const error = ref('');

onMounted(async () => {
	// Choosing a plan can send the browser to Frappe Cloud's progress page, and then
	// onClose never runs. So the next page load reads the billing again.
	expireBilling();
	try {
		await openCloudSettings({
			context: cloudContext,
			target: target.value,
			panels: ['billing'],
			theme: 'auto',
			// Choosing a plan ends the trial, so the sidebar card reads the billing again.
			onClose: refreshBilling,
		});
	} catch (reason) {
		error.value =
			reason instanceof Error
				? reason.message
				: __('Could not open Frappe Cloud billing.');
	}
});

onUnmounted(closeCloudSettings);
</script>
