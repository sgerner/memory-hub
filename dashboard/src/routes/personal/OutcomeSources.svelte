<script lang="ts">
	import { contextualActionLabel } from '$lib/a11y-links';
	import { parseEvidencePointers } from '$lib/radar-work';
	import { watchUrl } from './outcomes';

	let { evidence = [], title, feed, workId, watchId, watchTitle }: {
		evidence?: string[]; title: string; feed?: string; workId?: string; watchId?: string | null; watchTitle?: string
	} = $props();
	const labels: Record<string,string> = {
		emails:'Email', documents:'Document', code:'Code', obsidian:'Note', agent:'Memory'
	};

	const referenceNames: Record<string,string> = {
		calendar:'Calendar event', contacts:'Contact', changes:'Proposed change', task:'Task'
	};
	const references = $derived([...new Set(evidence.map(ref => ref.split(':')[0])
		.filter(category => Object.hasOwn(referenceNames, category)))]);
	const links = $derived.by(() => {
		const sources = parseEvidencePointers(evidence).map(({href,category}, i, all) => ({
			href, label: labels[category] + (all.length > 1 ? ' ' + (i + 1) : '')
		}));
		if (watchId) {
			sources.push({
				label: watchTitle?.trim() ? 'Watch: ' + watchTitle.trim() : 'Inspect watch',
				href: watchUrl(watchId)
			});
		}
		const refs = evidence.filter(ref => /^(work|radar|draft):[a-zA-Z0-9_.-]{1,128}$/.test(ref));
		const work = workId || refs.find(ref => ref.startsWith('work:'))?.slice(5);
		const radar = refs.find(ref => ref.startsWith('radar:'))?.slice(6);
		const draft = refs.some(ref => ref.startsWith('draft:'));
		if (work) {
			sources.push({label:'View tracked work',href:'/personal?view=Today&work=' + encodeURIComponent(work) + '#tracked-work'});
		}
		// Accepted Radar items leave Inbox. Their source links and tracked work remain available.
		if (feed === 'radar' || (radar && !work)) {
			sources.push({label:'Review in Inbox',href:'/personal?view=Inbox' + (radar ? '&radar=' + radar + '#radar-' + radar : '')});
		}
		// A draft reference alone cannot select a mailbox or identify a sendable draft.
		if (draft || feed === 'replies') {
			sources.push({label:draft ? 'Review Mail history' : 'Review in Mail',href:draft ? '/mail#history-heading' : '/mail'});
		}
		return sources;
	});
</script>

{#if links.length || references.length}
	<ul aria-label={contextualActionLabel('Sources',title)} class="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
		{#each links as source}
			<li>
				<a href={source.href} aria-label={contextualActionLabel(source.label,title)}
					class="inline-flex min-h-9 items-center gap-1 text-primary-300 underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-primary-400">
					{source.label} <span aria-hidden="true">↗</span>
				</a>
			</li>
		{/each}
		{#each references as category}
			<li class="text-surface-300">{referenceNames[category]}</li>
		{/each}
	</ul>
{/if}
