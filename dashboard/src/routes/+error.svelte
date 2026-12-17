<script lang="ts">
	import { page } from '$app/state';

	const status = $derived(page.status || 500);
	const summary = $derived(
		status === 404
			? 'Page not found'
			: status === 403
				? 'Access denied'
				: status === 502 || status === 503
					? 'Service unavailable'
					: 'Something went wrong'
	);
	const fallbackMessage = $derived(
		status === 404
			? 'The page you requested could not be found.'
			: status === 403
				? 'You do not have permission to view this page.'
				: status === 502 || status === 503
					? 'The service is temporarily unavailable. Please try again in a moment.'
					: 'An unexpected error occurred while loading this page.'
	);
	const message = $derived(page.error?.message?.trim() || fallbackMessage);
</script>

<svelte:head>
	<title>{status} — Memory Hub</title>
</svelte:head>

<main id="main-content" tabindex="-1" class="mx-auto w-full max-w-5xl min-w-0">
	<section class="card preset-tonal-error space-y-4 p-6 wrap-anywhere sm:p-8">
		<p class="text-sm font-medium uppercase tracking-wider">Error {status}</p>
		<h1 class="text-3xl font-semibold tracking-tight">{status} — {summary}</h1>
		<p class="max-w-2xl text-base leading-relaxed">{message}</p>
		<div class="pt-2">
			<a
				href="/"
				class="btn preset-tonal-primary min-h-11 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
			>
				Back to Memory Hub
			</a>
		</div>
	</section>
</main>
