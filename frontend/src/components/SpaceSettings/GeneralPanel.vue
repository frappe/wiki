<template>
	<div class="divide-y divide-outline-gray-1">
		<SettingsRow
			:title="__('Space Name')"
			:description="__('Shown in the sidebar, the switcher and the reader header')"
		>
			<FormControl
				v-model="spaceName"
				class="w-64"
				type="text"
				:disabled="savingName"
				:placeholder="__('Space name')"
				@blur="saveSpaceName"
				@keydown.enter="$event.target.blur()"
			/>
		</SettingsRow>

		<SettingsRow
			:title="__('Page Title Suffix')"
			:description="
				__('Added to the browser title of pages with no meta title, e.g. Workflow | ERPNext Documentation. Defaults to the space name.')
			"
		>
			<FormControl
				v-model="titleSuffix"
				class="w-64"
				type="text"
				:disabled="savingSuffix"
				:placeholder="space.doc?.space_name"
				@blur="saveTitleSuffix"
				@keydown.enter="$event.target.blur()"
			/>
		</SettingsRow>

		<SettingsRow
			:title="__('Route Prefix')"
			:description="routeDescription"
		>
			<Button variant="outline" @click="openUpdateRoutesDialog">
				{{ __('Update') }}
			</Button>
		</SettingsRow>

		<SettingsRow
			:title="__('Published')"
			:description="__('Make this wiki space publicly accessible')"
		>
			<Switch
				v-model="isPublished"
				:disabled="updatingPublishSetting"
				@update:modelValue="updatePublishSetting"
			/>
		</SettingsRow>

		<SettingsRow
			:title="__('Space Logo')"
			:description="
				__('Shown in the reader header and on generated social preview images')
			"
		>
			<SpaceIdentityPicker
				:identity="space.doc || {}"
				:label="spaceName"
				@update="saveIdentity"
			/>
		</SettingsRow>

		<SettingsRow
			:title="__('Clone Space')"
			:description="__('Create a new space with the same structure')"
		>
			<Button variant="outline" @click="openCloneDialog">
				{{ __('Clone') }}
			</Button>
		</SettingsRow>

		<SettingsRow
			v-if="spaceStore.canDeleteSpace"
			:title="__('Delete Space')"
			:description="__('Permanently delete this space and all its pages')"
		>
			<Button variant="subtle" theme="red" @click="openDeleteDialog">
				{{ __('Delete') }}
			</Button>
		</SettingsRow>

		<!-- Keep these inside Settings: a dialog mounted before Settings opens stays aria-hidden. -->
		<Dialog v-model:open="showUpdateRoutesDialog">
			<template #title>
				<h3 class="text-2xl-semibold text-ink-gray-9">
					{{ __('Update Wiki Space Routes') }}
				</h3>
			</template>
			<template #default>
				<div class="space-y-4 py-2">
					<FormControl
						type="text"
						:label="__('Current Base Route')"
						:modelValue="space.doc?.route"
						:disabled="true"
					/>
					<FormControl
						type="text"
						:label="__('New Base Route')"
						v-model="newRoute"
						:placeholder="__('Enter new route (without leading slash)')"
					/>
				</div>
			</template>
			<template #actions="{ close }">
				<div class="flex justify-end gap-2">
					<Button variant="outline" @click="close">{{ __('Cancel') }}</Button>
					<Button
						variant="solid"
						:loading="updatingRoutes"
						@click="updateRoutes(close)"
					>
						{{ __('Update Routes') }}
					</Button>
				</div>
			</template>
		</Dialog>

		<Dialog v-model:open="showCloneDialog">
			<template #title>
				<h3 class="text-2xl-semibold text-ink-gray-9">
					{{ __('Clone Wiki Space') }}
				</h3>
			</template>
			<template #default>
				<div class="space-y-4 py-2">
					<FormControl
						type="text"
						:label="__('New Space Route')"
						v-model="cloneRoute"
						:placeholder="__('Enter new route (without leading slash)')"
					/>
				</div>
			</template>
			<template #actions="{ close }">
				<div class="flex justify-end gap-2">
					<Button variant="outline" @click="close">{{ __('Cancel') }}</Button>
					<Button
						variant="solid"
						:loading="cloningSpace"
						@click="cloneSpace(close)"
					>
						{{ __('Start Cloning') }}
					</Button>
				</div>
			</template>
		</Dialog>

		<Dialog v-model:open="showDeleteDialog">
			<template #title>
				<h3 class="truncate text-2xl-semibold text-ink-gray-9">
					{{ __('Delete Space {0}', [savedName]) }}
				</h3>
			</template>
			<template #default>
				<div class="space-y-4">
					<div class="space-y-2">
						<p class="text-p-base text-ink-gray-7">
							{{ __('This cannot be undone. Deleting the space also removes:') }}
						</p>
						<ul class="list-disc space-y-1 ps-5 text-p-sm text-ink-gray-5">
							<li><bdi>{{ pagesLabel }}</bdi></li>
							<li>{{ __('Their revision history') }}</li>
							<li>{{ __('Every change request') }}</li>
						</ul>
					</div>
					<FormControl
						v-model="confirmName"
						type="text"
						:placeholder="savedName"
					>
						<template #label>
							<span>{{ confirmLabel[0] }}</span>
							<Tooltip :text="__('Click to copy')">
								<button
									type="button"
									class="inline-flex h-6 items-center rounded-4 bg-surface-gray-2 px-1.5 text-xs-medium text-ink-gray-7 hover:bg-surface-gray-3"
									@click.prevent="copySpaceName"
								>
									{{ savedName }}
								</button>
							</Tooltip>
							<span>{{ confirmLabel[1] }}</span>
						</template>
					</FormControl>
				</div>
			</template>
			<template #actions>
				<div class="flex justify-end gap-2">
					<Button variant="outline" @click="showDeleteDialog = false">
						{{ __('Cancel') }}
					</Button>
					<Button
						variant="solid"
						theme="red"
						:disabled="confirmName.trim() !== savedName"
						:loading="space.delete.loading"
						@click="deleteSpace"
					>
						{{ __('Delete Space') }}
					</Button>
				</div>
			</template>
		</Dialog>
	</div>
</template>

<script setup>
import {
	Button,
	Dialog,
	FormControl,
	SettingsRow,
	Switch,
	Tooltip,
	createResource,
	toast,
} from 'frappe-ui';
import { computed, ref, watch } from 'vue';
import { useRouter } from 'vue-router';

import { useSpaceIdentitySaver } from '../../composables/useSpaceIdentitySaver.js';
import { useSpaceSettings } from '../../composables/useSpaceSettings.js';
import { useSpaceStore } from '../../stores/space.js';
import SpaceIdentityPicker from '../SpaceIdentityPicker.vue';

const props = defineProps({
	space: {
		type: Object,
		required: true,
	},
});

const spaceName = ref('');
const savingName = ref(false);
const titleSuffix = ref('');
const savingSuffix = ref(false);
const isPublished = ref(true);
const updatingPublishSetting = ref(false);
const showDeleteDialog = ref(false);
const confirmName = ref('');
const showUpdateRoutesDialog = ref(false);
const newRoute = ref('');
const updatingRoutes = ref(false);
const showCloneDialog = ref(false);
const cloneRoute = ref('');
const cloningSpace = ref(false);

const router = useRouter();
const spaceStore = useSpaceStore();
const { close: closeSettings } = useSpaceSettings();
const savedName = computed(() => props.space.doc?.space_name || '');
const confirmLabel = computed(() => __('Type {0} to confirm', []).split('{0}'));

const spaceStats = createResource({
	url: 'wiki.api.wiki_space.get_space_stats',
	makeParams: () => ({ spaces: [props.space.doc?.name] }),
});
const pagesLabel = computed(() => {
	const pages = spaceStats.data?.[props.space.doc?.name]?.pages;
	if (pages === undefined) return __('All its pages');
	return pages === 1 ? __('1 page') : __('{0} pages', [pages]);
});

// Renaming the space never moves its pages — the route is changed on purpose,
// through the flow next to it, because every published URL depends on it.
const routeDescription = computed(() =>
	// LRI ... PDI keeps the path left to right inside right-to-left text.
	__('Pages live under {0}', [
		`\u2066/${props.space.doc?.route || ''}/…\u2069`,
	]),
);

watch(
	() => props.space.doc,
	(doc) => {
		if (doc) {
			spaceName.value = doc.space_name || '';
			titleSuffix.value = doc.meta_title_suffix || '';
			isPublished.value = Boolean(doc.is_published);
		}
	},
	{ immediate: true },
);

// The picker only says what was chosen; a settings panel has no Save button,
// so the choice is written the moment it is made.
const saveIdentity = useSpaceIdentitySaver(() => props.space);

async function updatePublishSetting(value) {
	updatingPublishSetting.value = true;
	try {
		await props.space.setValue.submit({ is_published: value ? 1 : 0 });
	} catch (error) {
		console.error('Failed to update publish setting:', error);
		isPublished.value = !value;
	} finally {
		updatingPublishSetting.value = false;
	}
}

async function saveSpaceName() {
	const saved = props.space.doc?.space_name || '';
	const next = spaceName.value.trim();
	// An empty name would leave the space unnamed everywhere it is listed.
	if (!next || next === saved) {
		spaceName.value = saved;
		return;
	}
	savingName.value = true;
	try {
		await props.space.setValue.submit({ space_name: next });
		spaceName.value = next;
	} catch (error) {
		spaceName.value = saved;
		toast.error(error.messages?.[0] || __('Failed to rename the space'));
	} finally {
		savingName.value = false;
	}
}

async function saveTitleSuffix() {
	const saved = props.space.doc?.meta_title_suffix || '';
	const next = titleSuffix.value.trim();
	if (next === saved) {
		titleSuffix.value = saved;
		return;
	}
	savingSuffix.value = true;
	try {
		await props.space.setValue.submit({ meta_title_suffix: next });
		titleSuffix.value = next;
	} catch (error) {
		titleSuffix.value = saved;
		toast.error(error.messages?.[0] || __('Failed to save the title suffix'));
	} finally {
		savingSuffix.value = false;
	}
}

function openUpdateRoutesDialog() {
	newRoute.value = props.space.doc?.route || '';
	showUpdateRoutesDialog.value = true;
}

async function updateRoutes(close) {
	if (!newRoute.value?.trim()) {
		return;
	}

	updatingRoutes.value = true;
	try {
		await props.space.updateRoutes.submit({
			new_route: newRoute.value.trim(),
		});
		close();
		await props.space.reload();
		await spaceStore.refreshTree();
	} catch (error) {
		console.error('Failed to update routes:', error);
	} finally {
		updatingRoutes.value = false;
	}
}

function openCloneDialog() {
	const route = props.space.doc?.route;
	cloneRoute.value = route ? `${route}-copy` : '';
	showCloneDialog.value = true;
}

async function cloneSpace(close) {
	if (!cloneRoute.value?.trim()) {
		return;
	}

	cloningSpace.value = true;
	try {
		await props.space.cloneWikiSpace.submit({
			new_space_route: cloneRoute.value.trim(),
		});
		toast.success(__('Cloning started in background'));
		close();
	} catch (error) {
		console.error('Failed to start clone:', error);
		toast.error(error.messages?.[0] || __('Error starting clone'));
	} finally {
		cloningSpace.value = false;
	}
}

function openDeleteDialog() {
	confirmName.value = '';
	showDeleteDialog.value = true;
	spaceStats.fetch();
}

async function copySpaceName() {
	try {
		await navigator.clipboard.writeText(savedName.value);
		toast.success(__('Space name copied'));
	} catch {
		toast.error(__('Could not copy the space name'));
	}
}

async function deleteSpace() {
	try {
		await props.space.delete.submit();
	} catch (error) {
		toast.error(error.messages?.[0] || __('Failed to delete the space'));
		return;
	}
	showDeleteDialog.value = false;
	closeSettings();
	router.push({ name: 'AllSpaces' });
}
</script>
