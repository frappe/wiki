import { getBilling } from '@frappe/cloud-sdk/api';
import { StorageSerializers, useStorage } from '@vueuse/core';
import { computed } from 'vue';

import { getTrialNotice } from '@/lib/trialNotice';

// Days left change once a day, and each read goes through Pilot to Frappe Cloud.
const CACHE_MS = 6 * 60 * 60 * 1000;
const DISMISS_MS = 24 * 60 * 60 * 1000;

// Frappe enables this only for a System Manager on a Frappe Cloud v2 site.
export const cloudContext = window.cloud_settings ?? { enabled: false };
export const isCloudBillingAvailable = cloudContext.enabled === true;

const cached = useStorage('wiki:cloud-billing', null, undefined, {
	serializer: StorageSerializers.object,
});
const dismissedAt = useStorage('wiki:trial-card-dismissed-at', 0);

export const trialNotice = computed(() =>
	isCloudBillingAvailable ? getTrialNotice(cached.value?.trial) : null,
);

// An ended trial ignores the dismissal: its notice is not dismissible.
export const isTrialCardShown = computed(
	() =>
		Boolean(trialNotice.value) &&
		!(
			trialNotice.value.dismissible &&
			Date.now() - dismissedAt.value < DISMISS_MS
		),
);

export function dismissTrialCard() {
	dismissedAt.value = Date.now();
}

export async function refreshBilling() {
	try {
		const { trial } = await getBilling();
		cached.value = { trial: trial ?? null, fetchedAt: Date.now() };
	} catch (error) {
		// A self-hosted Pilot has the same credentials but no Frappe Cloud behind it,
		// so it refuses every read. Caching the failure stops a retry on every page.
		console.warn('[wiki] could not read the Frappe Cloud billing', error);
		cached.value = { trial: null, fetchedAt: Date.now() };
	}
}

export function expireBilling() {
	if (cached.value) cached.value = { ...cached.value, fetchedAt: 0 };
}

let isLoaded = false;

export function loadBillingOnce() {
	if (isLoaded || !isCloudBillingAvailable) return;
	isLoaded = true;
	if (Date.now() - (cached.value?.fetchedAt ?? 0) >= CACHE_MS) refreshBilling();
}
