<script lang="ts">
	let {data, form} = $props();
	const link = (category?:string,id?:string) => category && id &&
		/^(agent|emails|documents|obsidian|code)$/.test(category) && /^[a-zA-Z0-9_-]+$/.test(id)
		? '/memories/'+category+'/'+id : null;
</script>
<svelte:head><title>{data.view} · Personal Hub</title></svelte:head>
<section class="personal">
	<header><small>PERSONAL HUB</small><h1>{data.view}</h1></header>
	<nav aria-label="Personal workspace">
		{#each data.views as v}
			<a href={'/personal?view='+v} aria-current={v===data.view?'page':undefined}>{v}</a>
		{/each}
	</nav>
	{#if form?.message}<p role="status">{form.message}</p>{/if}
	{#if data.error}
		<p role="alert">This view is unavailable. Check the personal bridge and dashboard connection.</p>
	{:else if data.view==='Agents'}
        <h2>Personal bridge · past 30 days</h2>
        {#each data.result.items || [] as agent}
            <article>
                <h2>{agent.name}</h2>
                <div class="metrics">
                    {#each [['Calls',agent.calls],['Errors',agent.errors],['p95 latency (ms)',agent.p95_ms],['Result bytes',agent.bytes],['Adaptive recalls',agent.context_calls],['Abstentions',agent.abstained],['Helpful ratings',agent.helpful]] as metric}
                        <div><small>{metric[0]}</small><h2>{metric[1] ?? '—'}</h2></div>
                    {/each}
                </div>
                <details><summary>Tool activity</summary>
                    {#each agent.actions || [] as entry}
                        <p>{entry.tool}.{entry.action} · {entry.calls} calls · {entry.errors} errors</p>
                    {/each}
                </details>
            </article>
        {/each}
	{:else}
        {#if data.view==='Library'}
            <form method="GET">
                <input type="hidden" name="view" value="Library"/>
                <input name="query" aria-label="Filter sources" placeholder="Filter titles and excerpts"/>
                <select name="category" aria-label="Source type">
                    <option value="">All sources</option>
                    {#each ['agent','code','documents','obsidian','emails','contacts','calendar'] as category}
                        <option value={category}>{category}</option>
                    {/each}
                </select>
                <button>Filter</button>
            </form>
        {/if}
		{#if data.view==='Ask'||data.view==='Research'}
			<form method="POST">
				<input type="hidden" name="intent" value={data.view==='Ask'?'ask':'watch'}/>
				<input aria-label="Search terms" name="query" value={form?.query || ''} placeholder="Search your indexed sources" maxlength="500" required/>
				{#if data.view==='Research'}
					<select name="days" aria-label="Frequency"><option value="7">Weekly</option><option value="1">Daily</option></select>
				{/if}
				<button>{data.view==='Ask'?'Search':'Watch topic'}</button>
			</form>
		{/if}
		{#if form?.answer?.partial}<p>Some sources did not respond.</p>{/if}
		{#each (data.view==='Ask'?form?.answer?.results:data.result.items) || [] as item}
			{@const href=link(item.category,item.id)}
			<article>
				<small>{[item.category || item.kind || item.actor,item.occurred_at?.slice(0,10),item.status].filter(Boolean).join(' · ')}</small>
				<h2>{item.name || item.title || item.query || item.summary || item.body?.name}</h2>
                {#if item.name && (data.view==='People' || data.view==='Projects')}
                    <a href={'/personal?view=Timeline&'+(data.view==='People'?'person':'project')+'='+encodeURIComponent(item.name)}>View timeline · {item.source_count} sources</a>
                {/if}
                {#if item.projects?.length || item.people?.length}
                    <p>{[...(item.projects || []), ...(item.people || [])].join(' · ')}</p>
                {/if}
				{#if item.text}<p>{item.text.slice(0,360)}</p>{/if}
				{#if href}<a href={href}>Open source ↗</a>{/if}
				{#if item.evidence && !Array.isArray(item.evidence)}
                    <p>{item.evidence.signals.map(s=>s.replaceAll('_',' ')).join(' · ')}
                        {item.evidence.plan_age_days ? ' · '+item.evidence.plan_age_days+' days old' : ''}</p>
                {/if}
                {#each (Array.isArray(item.evidence) ? item.evidence : item.results || []) as proof}
					{@const source=link(proof.category,proof.id)}
					<blockquote>{proof.excerpt}</blockquote>
					{#if source}<a href={source}>View evidence ↗</a>{/if}
				{/each}
				{#if item.body}
					<p>{item.body.operation} · {item.body.root} / {item.body.name}</p>
					<pre>{item.body.content}</pre>
				{/if}
				{#if ['Inbox','Approvals','Research'].includes(data.view)}
					<form method="POST">
						<input type="hidden" name="id" value={item.id}/>
						{#if data.view==='Research'}
							<button name="intent" value="stop">Stop watching</button>
						{:else if data.view==='Approvals'}
							<input type="hidden" name="intent" value="change"/>
							<button name="decision" value="approve">Apply change</button><button name="decision" value="reject">Reject</button>
						{:else}
							<input type="hidden" name="intent" value="review"/>
							<button name="decision" value="accept">Accept</button><button name="decision" value="dismiss">Dismiss</button>
						{/if}
					</form>
				{/if}
			</article>
		{:else}
			{#if data.view!=='Ask'||form?.answer}<p>{data.view==='Ask'?'No matching excerpts. Try different terms.':'Nothing here yet.'}</p>{/if}
		{/each}
		{#if data.view==='Ask' && form?.answer}
			<form method="POST">
				<input type="hidden" name="intent" value="rate"/><input type="hidden" name="id" value={form.answer.id}/>
				{#each ['helpful','missed','irrelevant','stale'] as rating}<button name="rating" value={rating}>{rating}</button>{/each}
			</form>
		{/if}
	{/if}
</section>
<style>
	.personal{max-width:64rem;margin:2rem auto;overflow-wrap:anywhere}
	h1{font-size:2.2rem;font-weight:700} h2{font-size:1.12rem;font-weight:600}
	nav,form{display:flex;flex-wrap:wrap;gap:.55rem;margin:1rem 0}
	nav a,button,select,input{padding:.45rem .8rem;border-radius:.6rem;background:#1c2537;color:#eef2ff}
	nav a[aria-current],button:hover,nav a:hover{background:#5240ae;color:white}
	button{cursor:pointer} input{flex:1;min-width:12rem}
	article{padding:1rem 0;border-bottom:1px solid var(--border)}
	article a,small{color:#c4b5fd} p,blockquote{margin:.65rem 0;color:#ccd4e4}
	pre{white-space:pre-wrap;background:#0b1120;padding:1rem;max-height:24rem;overflow:auto}
	.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(10rem,1fr));gap:1rem}
</style>
