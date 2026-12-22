<script lang="ts">
	import { enhance } from '$app/forms';
	import type { WorkDraft } from '$lib/radar-work';
	import { contextualActionLabel } from '$lib/a11y-links';
	import { createPersonalEnhancer, restoreSubmitterFocus } from '$lib/personal-enhance';

	type Item = {
		id:string; title?:string; version?:number; owner?:string; next_step?:string;
		due_date?:string; status?:string;
	};
	let { item, requestId, draft }: {
		item?:Item; requestId:string; draft?:WorkDraft
	} = $props();
	const previous = $derived(draft && draft.id === (item?.id ?? '') && draft.version === (item?.version ?? 0)
		? draft : undefined);
	const label = $derived(item ? 'Edit tracked work' : 'Add goal');
	const time = $derived(item?.due_date?.slice(11));
	let detailsEl = $state<HTMLDetailsElement | undefined>();
	let summaryEl = $state<HTMLElement | undefined>();
	const enhanceEditor = createPersonalEnhancer({
		onAfterUpdate: ({ submitter }) => {
			if (detailsEl && !detailsEl.open) {
				if (summaryEl?.isConnected && document.activeElement === document.body) {
					summaryEl.focus();
				}
				return;
			}
			if (
				!restoreSubmitterFocus(submitter) &&
				summaryEl?.isConnected &&
				document.activeElement === document.body
			) {
				summaryEl.focus();
			}
		}
	});
</script>

<details bind:this={detailsEl} open={Boolean(previous)} class="my-3 text-sm">
	<summary bind:this={summaryEl} class="w-fit cursor-pointer py-3 font-medium text-primary-300 hover:text-primary-200 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
		aria-label={contextualActionLabel(label,item?.title)}>{label}</summary>
	<form method="POST" use:enhance={enhanceEditor} aria-label={contextualActionLabel(label,item?.title) ?? label}
		class="grid gap-4 rounded-xl border border-surface-800 bg-surface-900/50 p-4 sm:grid-cols-2 sm:p-5">
		<input type="hidden" name="intent" value={item ? 'editWork' : 'createGoal'} />
		{#if item}
			<input type="hidden" name="id" value={item.id} />
			<input type="hidden" name="version" value={item.version} />
		{:else}
			<input type="hidden" name="request_id" value={previous?.request_id || requestId} />
			<label class="sm:col-span-2">Goal title
				<input class="input mt-1.5" name="title" value={previous?.title ?? ''} maxlength="500" required />
			</label>
		{/if}
		<label>Owner
			<input class="input mt-1.5" name="owner" value={previous?.owner ?? item?.owner ?? 'Me'} maxlength="120" required />
		</label>
		<label>Due date <span class="text-surface-400">(optional)</span>
			<input class="input mt-1.5" name="due_date" type="date" value={previous?.due_date ?? item?.due_date?.slice(0,10) ?? ''} />
			{#if time}
				<span class="mt-1.5 block text-xs leading-5 text-surface-300">Changing the date keeps {time}. Clearing it also removes the time.</span>
			{/if}
		</label>
		<label class="sm:col-span-2">Next step{#if item} <span class="text-surface-400">(optional)</span>{/if}
			<input class="input mt-1.5" name="next_step" value={previous?.next_step ?? item?.next_step ?? ''}
				maxlength="1000" placeholder="What will you do next?" required={!item} />
		</label>
		{#if item}
			<label>Status
				<select class="select mt-1.5" name="status" value={previous?.status ?? ''}>
					<option value="">Keep {item.status?.replaceAll('_',' ') || 'current status'}</option>
					{#if item.status === 'blocked'}
						<option value="open">Unblock and set to open</option>
					{:else}
						<option value="blocked">Mark blocked</option>
					{/if}
				</select>
			</label>
		{:else}
			<label>Project <span class="text-surface-400">(optional)</span>
				<input class="input mt-1.5" name="project" value={previous?.project ?? ''} maxlength="150" />
			</label>
		{/if}
		<button class="btn preset-filled-primary-500 min-h-11 self-end justify-self-start text-sm sm:justify-self-end"
			aria-label={item ? contextualActionLabel('Save changes',item.title) : undefined}>{item ? 'Save changes' : 'Create goal'}</button>
	</form>
</details>
