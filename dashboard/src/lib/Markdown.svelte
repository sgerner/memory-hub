<script lang="ts">
	import type { InlineSegment, MarkdownBlock } from './markdown.ts';
	import Markdown from './Markdown.svelte';

	let { blocks }: { blocks: MarkdownBlock[] } = $props();

	const headingTag = (level: number): string => `h${Math.min(6, Math.max(2, level + 1))}`;
</script>

{#snippet inline(segments: InlineSegment[])}
	{#each segments as segment, i (i)}
		{#if segment.code}<code class="md-code">{segment.text}</code>{:else if segment.href}{#if segment.bold && segment.italic}<strong><em><a class="md-link" href={segment.href} rel="noopener noreferrer">{segment.text}</a></em></strong>{:else if segment.bold}<strong><a class="md-link" href={segment.href} rel="noopener noreferrer">{segment.text}</a></strong>{:else if segment.italic}<em><a class="md-link" href={segment.href} rel="noopener noreferrer">{segment.text}</a></em>{:else if segment.strike}<s><a class="md-link" href={segment.href} rel="noopener noreferrer">{segment.text}</a></s>{:else}<a class="md-link" href={segment.href} rel="noopener noreferrer">{segment.text}</a>{/if}{:else if segment.bold && segment.italic}<strong><em>{segment.text}</em></strong>{:else if segment.bold}<strong>{segment.text}</strong>{:else if segment.italic}<em>{segment.text}</em>{:else if segment.strike}<s>{segment.text}</s>{:else}{segment.text}{/if}
	{/each}
{/snippet}

<div class="md">
	{#each blocks as block, i (i)}
		{#if block.type === 'heading'}
			<svelte:element this={headingTag(block.level)} class="md-h md-h{Math.min(6, Math.max(2, block.level + 1))}">
				{@render inline(block.segments)}
			</svelte:element>
		{:else if block.type === 'paragraph'}
			<p class="md-p">{@render inline(block.segments)}</p>
		{:else if block.type === 'code'}
			<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
			<pre class="md-pre" tabindex="0" role="region" aria-label="Code block"><code>{block.text}</code></pre>
		{:else if block.type === 'quote'}
			<blockquote class="md-quote"><Markdown blocks={block.children} /></blockquote>
		{:else if block.type === 'hr'}
			<hr class="md-hr" />
		{:else if block.type === 'list'}
			{#if block.ordered}
				<ol class="md-list" start={block.start}>
					{#each block.items as item, j (j)}
						<li class="md-li" style="--md-level: {item.level}">
							{#if item.checked !== null}<span aria-hidden="true">{item.checked ? '☑ ' : '☐ '}</span><span class="sr-only">{item.checked ? 'Done:' : 'Not done:'}</span>{/if}{@render inline(item.segments)}
						</li>
					{/each}
				</ol>
			{:else}
				<ul class="md-list">
					{#each block.items as item, j (j)}
						<li class="md-li" style="--md-level: {item.level}">
							{#if item.checked !== null}<span aria-hidden="true">{item.checked ? '☑ ' : '☐ '}</span><span class="sr-only">{item.checked ? 'Done:' : 'Not done:'}</span>{/if}{@render inline(item.segments)}
						</li>
					{/each}
				</ul>
			{/if}
		{:else if block.type === 'table'}
			<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
			<div class="md-table-wrap" tabindex="0" role="region" aria-label="Data table">
				<table class="md-table">
					<thead>
						<tr>
							{#each block.header as cell, j (j)}<th scope="col">{@render inline(cell)}</th>{/each}
						</tr>
					</thead>
					<tbody>
						{#each block.rows as row, r (r)}
							<tr>
								{#each row as cell, c (c)}<td>{@render inline(cell)}</td>{/each}
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{/if}
	{/each}
</div>

<style>
	.md { min-width: 0; }
	.md-p { margin: 0 0 1.1rem; line-height: 1.75; overflow-wrap: anywhere; }
	.md-p:last-child, .md-list:last-child { margin-bottom: 0; }
	.md-h { margin: 1.75rem 0 0.75rem; line-height: 1.3; font-weight: 650; overflow-wrap: anywhere; }
	.md-h:first-child { margin-top: 0; }
	.md-h2 { font-size: 1.45rem; }
	.md-h3 { font-size: 1.22rem; }
	.md-h4 { font-size: 1.08rem; }
	.md-h5, .md-h6 { font-size: 1rem; }
	.md-list { margin: 0 0 1.1rem; padding-left: 1.4rem; line-height: 1.7; }
	.md-li { margin-left: calc(var(--md-level, 0) * 1.25rem); overflow-wrap: anywhere; }
	.md-li::marker { color: var(--color-primary-300); }
	.md-quote { margin: 0 0 1.1rem; padding: 0.25rem 0 0.25rem 1rem; border-left: 3px solid var(--border); color: var(--color-surface-200); }
	.md-hr { border: 0; border-top: 1px solid var(--border); margin: 1.5rem 0; }
	.md-code { font-family: var(--font-mono); font-size: 0.85em; background: rgba(255,255,255,0.07); border: 1px solid var(--border-dim); padding: 0.08em 0.35em; overflow-wrap: anywhere; }
	.md-pre { margin: 0 0 1.1rem; padding: 1rem; overflow-x: auto; background: rgba(255,255,255,0.035); border: 1px solid var(--border); font-family: var(--font-mono); font-size: 0.82rem; line-height: 1.65; }
	.md-pre:focus-visible { outline: 2px solid var(--color-primary-300); outline-offset: 2px; }
	.md-link { color: var(--color-primary-300); text-decoration: underline; text-underline-offset: 3px; overflow-wrap: anywhere; }
	.md-link:hover { color: var(--color-primary-200); }
	.md-link:focus-visible { outline: 2px solid var(--color-primary-300); outline-offset: 2px; }
	.md-table-wrap { overflow-x: auto; margin: 0 0 1.1rem; border: 1px solid var(--border); }
	.md-table-wrap:focus-visible { outline: 2px solid var(--color-primary-300); outline-offset: 2px; }
	.md-table { border-collapse: collapse; width: 100%; font-size: 0.92rem; }
	.md-table th, .md-table td { padding: 0.55rem 0.75rem; text-align: left; vertical-align: top; border-bottom: 1px solid var(--border-dim); overflow-wrap: anywhere; }
	.md-table th { font-family: var(--font-mono); font-size: 0.72rem; letter-spacing: 0.08em; text-transform: uppercase; color: var(--color-surface-200); background: rgba(255,255,255,0.04); }
	.md-table tbody tr:last-child td { border-bottom: 0; }
</style>
