import { env } from '$env/dynamic/private';
import { join } from 'node:path';

import { validateImapHost as validateImapHostWithAllowlist } from './imap-host';
import {
	emailWorkerDir,
	loadNamedJson,
	obsidianWorkerDir,
	readJson,
	settingsDir,
	sanitizeRelativePath,
	writeJson
} from './memory-hub';

export function validateImapHost(
	host: string,
	allowedInternalHosts = env.EMAIL_ALLOWED_INTERNAL_HOSTS
): string {
	return validateImapHostWithAllowlist(host, allowedInternalHosts);
}

export type EmailAccount = {
	name: string;
	host: string;
	port?: number | null;
	ssl?: boolean | null;
	user: string;
	password: string;
	folder?: string | null;
};

export type PublicEmailAccount = Omit<EmailAccount, 'password'> & {
	hasPassword: boolean;
};

export function redactEmailAccount(account: EmailAccount): PublicEmailAccount {
	return {
		name: account.name,
		host: account.host,
		port: account.port ?? null,
		ssl: account.ssl ?? null,
		user: account.user,
		folder: account.folder ?? null,
		hasPassword: Boolean(account.password)
	};
}

export type DocumentSettings = {
	sleep_interval: number;
	content_limit: number;
	source_paths: string[];
};

export type ObsidianSettings = {
	sleep_interval: number;
	content_limit: number;
	vault_path: string;
};

const emailAccountsPath = join(emailWorkerDir, 'accounts.json');
const documentSettingsPath = join(settingsDir, 'documents.json');
const obsidianSettingsPath = join(settingsDir, 'obsidian.json');

export async function loadEmailAccounts(): Promise<EmailAccount[]> {
	return loadNamedJson<EmailAccount[]>(emailWorkerDir, 'accounts.json', []);
}

export async function loadPublicEmailAccounts(): Promise<PublicEmailAccount[]> {
	const accounts = await loadEmailAccounts();
	return accounts.map(redactEmailAccount);
}

export async function saveEmailAccounts(accounts: EmailAccount[]): Promise<void> {
	await writeJson(emailAccountsPath, accounts);
}

export function normalizeDocumentSettings(configured: Record<string, unknown>): DocumentSettings {
	return {
		sleep_interval: Number(configured.sleep_interval ?? 300),
		content_limit: Number(configured.content_limit ?? 100000),
		source_paths: Array.isArray(configured.source_paths)
			? configured.source_paths
					.map((entry) => String(entry).trim())
					.filter(Boolean)
					.map((entry) => sanitizeRelativePath(entry))
			: []
	};
}

export async function loadDocumentSettings(): Promise<DocumentSettings> {
	const configured = await readJson<Record<string, unknown>>(documentSettingsPath, {});
	return normalizeDocumentSettings(configured);
}

export async function saveDocumentSettings(settings: DocumentSettings): Promise<void> {
	await writeJson(documentSettingsPath, settings);
}

export function normalizeObsidianSettings(configured: Record<string, unknown>): ObsidianSettings {
	return {
		sleep_interval: Number(configured.sleep_interval ?? 60),
		content_limit: Number(configured.content_limit ?? 100000),
		vault_path: String(configured.vault_path ?? '').trim()
	};
}

export async function loadObsidianSettings(): Promise<ObsidianSettings> {
	const configured = await readJson<Record<string, unknown>>(obsidianSettingsPath, {});
	return normalizeObsidianSettings(configured);
}

export async function saveObsidianSettings(settings: ObsidianSettings): Promise<void> {
	await writeJson(obsidianSettingsPath, settings);
}
