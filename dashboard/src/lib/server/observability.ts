import { backupDir, readJson, statusDir } from './memory-hub';

export type WorkerStatus = {
	service: string;
	status: string;
	current_account?: string;
	last_cycle_started_at?: string;
	last_cycle_finished_at?: string;
	last_success_at?: string;
	last_error?: string;
	items_processed?: number;
	items_total?: number;
	items_remaining?: number;
	primary_provider?: string;
	fallback_provider?: string;
	concurrency?: number;
	batch_size?: number;
	rate_limit_per_minute?: number;
	source?: string;
	updated_at?: string;
	details?: Record<string, unknown>;
};

export type ObservabilityCard = {
	label: string;
	file: string;
	data: WorkerStatus | null;
};

const knownStatuses: Array<[string, string]> = [
	['Docs worker', 'docs-worker.json'],
	['Email worker', 'email-worker.json'],
	['GitHub worker', 'github-worker.json'],
	['Obsidian worker', 'obsidian-worker.json'],
	['Enrichment worker', 'enricher-worker.json'],
	['Embedding worker', 'embedding-worker.json'],
	['Backup job', 'backup.json']
];

async function readWorkerStatus(path: string): Promise<WorkerStatus | null> {
	try {
		return await readJson<WorkerStatus | null>(path, null);
	} catch {
		return null;
	}
}

const OBSERVABILITY_CACHE_TTL_MS = 3_000;
let observabilityCache: { data: ObservabilityCard[]; expiresAt: number } | null = null;

export function clearObservabilityCache(): void {
	observabilityCache = null;
}

export async function loadObservability(): Promise<ObservabilityCard[]> {
	const now = Date.now();
	if (observabilityCache && observabilityCache.expiresAt > now) {
		return observabilityCache.data;
	}
	const data = await Promise.all(
		knownStatuses.map(async ([label, file]) => ({
			label,
			file,
			data:
				(await readWorkerStatus(`${statusDir}/${file}`)) ??
				(label === 'Embedding worker'
					? await readWorkerStatus(`${statusDir}/migration-worker.json`)
					: null)
		}))
	);
	observabilityCache = { data, expiresAt: Date.now() + OBSERVABILITY_CACHE_TTL_MS };
	return data;
}

export async function loadBackupManifest(): Promise<Record<string, unknown> | null> {
	return readJson<Record<string, unknown> | null>(`${backupDir}/manifest.json`, null);
}
