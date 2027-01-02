import { env } from '$env/dynamic/private';
import { error } from '@sveltejs/kit';
import {
	MEMORY_CATEGORIES,
	MEMORY_ID_PATTERN,
	assertSafeGatewayPath,
	isValidMemoryCategory,
	isValidMemoryId,
	validateMemoryReference,
	type MemoryCategory
} from './memory-reference.ts';

export {
	MEMORY_CATEGORIES,
	MEMORY_ID_PATTERN,
	assertSafeGatewayPath,
	isValidMemoryCategory,
	isValidMemoryId,
	validateMemoryReference,
	type MemoryCategory
};

const gatewayUrl = (env.MEMORY_GATEWAY_URL ?? 'http://memory-agent-gateway:3112').replace(/\/$/, '');

const DEFAULT_GATEWAY_TIMEOUT_MS = 15_000;

export type GatewayRequestInit = RequestInit & {
	timeoutMs?: number;
};

async function requestJson<T>(
	path: string,
	options: GatewayRequestInit,
	token: string
): Promise<T> {
	assertSafeGatewayPath(path);
	const { timeoutMs = DEFAULT_GATEWAY_TIMEOUT_MS, headers: extraHeaders, signal, ...fetchOptions } = options;
	const headers = new Headers(extraHeaders);
	if (!headers.has('Authorization')) {
		headers.set('Authorization', `Bearer ${token}`);
	}
	if (fetchOptions.body !== undefined && !headers.has('Content-Type')) {
		headers.set('Content-Type', 'application/json');
	}
	const timeoutSignal = AbortSignal.timeout(timeoutMs);
	const requestSignal = signal ? AbortSignal.any([signal, timeoutSignal]) : timeoutSignal;
	const response = await fetch(`${gatewayUrl}${path}`, {
		...fetchOptions,
		redirect: 'error',
		signal: requestSignal,
		headers
	});
	if (!response.ok) {
		let detail = `Gateway request failed (${response.status})`;
		try {
			const body = await response.json();
			detail = body.detail ?? detail;
		} catch {
			// Preserve the status-based message when a proxy returns non-JSON.
		}
		throw error(response.status, detail);
	}
	return response.json() as Promise<T>;
}

export async function gateway<T>(
	path: string,
	options: GatewayRequestInit = {}
): Promise<T> {
	const token = env.MEMORY_GATEWAY_TOKEN;
	if (!token) {
		throw error(500, 'Dashboard gateway token is not configured.');
	}
	return requestJson<T>(path, options, token);
}

/**
 * Mail calls use a separate server-only admin token (never sent to the
 * client) instead of the general dashboard gateway token.
 */
export async function mailGateway<T>(
	path: string,
	options: GatewayRequestInit = {}
): Promise<T> {
	const token = env.MEMORY_MAIL_ADMIN_TOKEN;
	if (!token) {
		throw error(500, 'Mail admin token is not configured.');
	}
	return requestJson<T>(path, options, token);
}

export async function download(category: string, id: string, index?: string): Promise<Response> {
	if (!['emails', 'documents', 'obsidian'].includes(category) || !MEMORY_ID_PATTERN.test(id)
		|| (index !== undefined && (category !== 'emails' || !/^\d{1,6}$/.test(index)))) {
		error(404, 'Unknown source');
	}
	const token = env.MEMORY_GATEWAY_TOKEN;
	if (!token) error(503, 'Gateway unavailable');
	const suffix = index === undefined ? 'original' : 'attachments/' + index;
	const response = await fetch(`${gatewayUrl}/v1/memories/${category}/${id}/${suffix}`, {
		headers: { Authorization: 'Bearer ' + token }, redirect: 'error', signal: AbortSignal.timeout(60000)
	});
	if (!response.ok) {
		await response.body?.cancel();
		error(response.status, 'Source unavailable. The original may have moved or access may be disabled.');
	}
	return new Response(response.body, { headers: {
		'Content-Type': 'application/octet-stream',
		'Content-Disposition': response.headers.get('content-disposition') ?? 'attachment',
		'Content-Security-Policy': "default-src 'none'; sandbox",
		'Cache-Control': 'private, no-store'
	} });
}
