<script lang="ts">
	const paths = {
		hub: 'M12 2 1 8l11 6 11-6zM2 12l10 5.5L22 12M2 16l10 5.5L22 16',
		personal: 'M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM4 21a8 7 0 0 1 16 0',
		mail: 'M3 5h18v14H3zM3 6l9 7 9-7',
		access: 'M10 13a5 5 0 1 0-7 7 5 5 0 0 0 7-7Zm0 0L20 3m-4 4 3 3m-1-5 3 3',
		settings: 'M3 6h4m5 0h9M3 17h10m5 0h3M12 6a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Zm6 11a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Z',
		search: 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6',
		add: 'M12 4v16M4 12h16',
		activity: 'M2 12h5l3-9 4 18 3-9h5',
		archive: 'M3 4h18v5H3zm2 5v11h14V9m-9 4h4',
		arrow: 'M5 12h14m-6-6 6 6-6 6',
		file: 'M5 3h9l5 5v13H5zM14 3v6h5M9 13h6m-6 4h4',
		code: 'M7 7l-5 5 5 5m10-10 5 5-5 5M14 4l-4 16',
		note: 'M4 4h16v10l-6 6H4zM14 20v-6h6M8 9h8',
		agent: 'M12 2Q13 11 22 12 13 13 12 22 11 13 2 12 11 11 12 2Z',
		warning: 'M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0ZM12 9v4m0 4h.01'
	};
	let { name, size = 20 }: { name: keyof typeof paths; size?: number } = $props();
</script>

<svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
	<path d={paths[name]} />
</svg>
