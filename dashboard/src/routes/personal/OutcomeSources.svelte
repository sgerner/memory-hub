<script lang="ts">
	import { contextualActionLabel } from '$lib/a11y-links';
	import { parseEvidencePointers } from '$lib/radar-work';

	let { evidence, title }: { evidence?: string[]; title: string } = $props();
	const links = $derived(parseEvidencePointers(evidence));
	const others = $derived((evidence ?? []).filter(ref => !links.some(link => link.label === ref)));
</script>

{#if links.length || others.length}
	<ul aria-label={contextualActionLabel('Sources',title)} class="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
		{#each links as source}
			<li>
				<a href={source.href} aria-label={contextualActionLabel('Open ' + source.label,title)}
					class="inline-flex min-h-9 items-center gap-1 text-primary-300 underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-primary-400">
					{source.label} <span aria-hidden="true">↗</span>
				</a>
			</li>
		{/each}
		{#each others as ref}
			<li class="text-surface-300">{ref}</li>
		{/each}
	</ul>
{/if}
