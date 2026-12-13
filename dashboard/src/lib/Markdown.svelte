<script lang="ts">
	import { MAX_BLOCK_DEPTH, type InlineSegment, type MarkdownBlock } from './markdown.ts';
	import Markdown from './Markdown.svelte';
	import { prefersReducedMotion } from 'svelte/motion';
	import { fade } from 'svelte/transition';

	let { blocks, depth = 0 }: { blocks: MarkdownBlock[]; depth?: number } = $props();

	const headingTag = (level: number): string => `h${Math.min(6, Math.max(2, level + 1))}`;

	// Iterative (no recursion) so rendering stays depth-bounded even if a
	// caller hands us blocks that bypassed the parser cap.
	function flattenQuoteText(rootBlocks: MarkdownBlock[]): string {
		const parts: string[] = [];
		const stack: MarkdownBlock[] = [...rootBlocks].reverse();
		while (stack.length > 0) {
			const current = stack.pop()!;
			if (current.type === 'quote') {
				for (let j = current.children.length - 1; j >= 0; j -= 1) {
					stack.push(current.children[j]);
				}
			} else if (current.type === 'paragraph' || current.type === 'heading') {
				const text = current.segments.map((s) => s.text).join('');
				if (text) parts.push(text);
			} else if (current.type === 'code') {
				if (current.text) parts.push(current.text);
			} else if (current.type === 'list') {
				for (const item of current.items) {
					const text = item.segments.map((s) => s.text).join('');
					if (text) parts.push(text);
				}
			} else if (current.type === 'table') {
				for (const row of [current.header, ...current.rows]) {
					const rowText = row
						.map((cell) => cell.map((s) => s.text).join(''))
						.filter(Boolean)
						.join(' ');
					if (rowText) parts.push(rowText);
				}
			}
		}
		return parts.join(' ');
	}

	const reduceMotion = prefersReducedMotion.current;

	const linkClass =
		'text-primary-400 underline underline-offset-4 wrap-anywhere transition-colors hover:text-primary-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400';
	const headingSizes: Record<number, string> = {
		2: 'text-2xl',
		3: 'text-xl',
		4: 'text-lg',
		5: 'text-base',
		6: 'text-base'
	};
	const indentClasses = ['ml-0', 'ml-4', 'ml-8', 'ml-12'];
	const indentClass = (level: number): string =>
		indentClasses[Math.min(indentClasses.length - 1, Math.max(0, level))];
</script>

{#snippet inline(segments: InlineSegment[])}
	{#each segments as segment, i (i)}
		{#if segment.code}<code class="rounded bg-surface-800 px-1.5 py-0.5 font-mono text-sm text-primary-200 wrap-anywhere">{segment.text}</code>{:else if segment.href}{#if segment.bold && segment.italic}<strong><em><a class={linkClass} href={segment.href} rel="noopener noreferrer">{segment.text}</a></em></strong>{:else if segment.bold}<strong><a class={linkClass} href={segment.href} rel="noopener noreferrer">{segment.text}</a></strong>{:else if segment.italic}<em><a class={linkClass} href={segment.href} rel="noopener noreferrer">{segment.text}</a></em>{:else if segment.strike}<s><a class={linkClass} href={segment.href} rel="noopener noreferrer">{segment.text}</a></s>{:else}<a class={linkClass} href={segment.href} rel="noopener noreferrer">{segment.text}</a>{/if}{:else if segment.bold && segment.italic}<strong><em>{segment.text}</em></strong>{:else if segment.bold}<strong>{segment.text}</strong>{:else if segment.italic}<em>{segment.text}</em>{:else if segment.strike}<s>{segment.text}</s>{:else}{segment.text}{/if}
	{/each}
{/snippet}

<div class="min-w-0 text-base leading-relaxed text-surface-100" transition:fade={{ duration: reduceMotion ? 0 : 240 }}>
	{#each blocks as block, i (i)}
		{#if block.type === 'heading'}
			<svelte:element this={headingTag(block.level)} class="mt-8 mb-3 font-semibold leading-snug tracking-tight text-surface-50 wrap-anywhere first:mt-0 {headingSizes[Math.min(6, Math.max(2, block.level + 1))]}">
				{@render inline(block.segments)}
			</svelte:element>
		{:else if block.type === 'paragraph'}
			<p class="mb-5 leading-7 wrap-anywhere last:mb-0">{@render inline(block.segments)}</p>
		{:else if block.type === 'code'}
			<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
			<pre tabindex="0" role="region" aria-label="Code block" class="mb-5 overflow-x-auto rounded-lg border border-surface-800 bg-surface-900 p-4 last:mb-0 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"><code class="font-mono text-sm leading-6 text-surface-100">{block.text}</code></pre>
		{:else if block.type === 'quote'}
			{#if depth < MAX_BLOCK_DEPTH}
				<blockquote class="mb-5 border-l-2 border-surface-700 pl-5 text-surface-300 last:mb-0"><Markdown blocks={block.children} depth={depth + 1} /></blockquote>
			{:else}
				{@const flattened = flattenQuoteText(block.children)}
				{#if flattened}
					<p class="mb-5 leading-7 wrap-anywhere last:mb-0">{flattened}</p>
				{/if}
			{/if}
		{:else if block.type === 'hr'}
			<hr class="my-8 border-t border-surface-800" />
		{:else if block.type === 'list'}
			{#if block.ordered}
				<ol class="mb-5 list-decimal space-y-1 pl-6 leading-7 marker:text-primary-400 last:mb-0" start={block.start}>
					{#each block.items as item, j (j)}
						<li class="wrap-anywhere {indentClass(item.level)}">
							{#if item.checked !== null}<span aria-hidden="true" class="text-primary-400">{item.checked ? '☑ ' : '☐ '}</span><span class="sr-only">{item.checked ? 'Done:' : 'Not done:'}</span>{/if}{@render inline(item.segments)}
						</li>
					{/each}
				</ol>
			{:else}
				<ul class="mb-5 list-disc space-y-1 pl-6 leading-7 marker:text-primary-400 last:mb-0">
					{#each block.items as item, j (j)}
						<li class="wrap-anywhere {indentClass(item.level)}">
							{#if item.checked !== null}<span aria-hidden="true" class="text-primary-400">{item.checked ? '☑ ' : '☐ '}</span><span class="sr-only">{item.checked ? 'Done:' : 'Not done:'}</span>{/if}{@render inline(item.segments)}
						</li>
					{/each}
				</ul>
			{/if}
		{:else if block.type === 'table'}
			<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
			<div tabindex="0" role="region" aria-label="Data table" class="mb-5 overflow-x-auto last:mb-0 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">
				<table class="w-full border-collapse text-sm">
					<thead>
						<tr class="border-b border-surface-700">
							{#each block.header as cell, j (j)}<th scope="col" class="px-3 py-2 text-left font-medium text-surface-200 wrap-anywhere">{@render inline(cell)}</th>{/each}
						</tr>
					</thead>
					<tbody class="divide-y divide-surface-800">
						{#each block.rows as row, r (r)}
							<tr>
								{#each row as cell, c (c)}<td class="px-3 py-2 align-top wrap-anywhere">{@render inline(cell)}</td>{/each}
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{/if}
	{/each}
</div>
