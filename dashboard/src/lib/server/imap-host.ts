import { isIP } from 'node:net';

const DNS_LABEL = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const NUMERIC_OR_HEX_LABEL = /^(?:\d+|0x[0-9a-f]+)$/i;
const DISALLOWED_INTERNAL_SUFFIXES = [
	'.localhost',
	'.local',
	'.internal',
	'.localdomain',
	'.home.arpa'
];

function normalizeHostToken(raw: string): string {
	let value = raw.trim().toLowerCase();
	if (value.startsWith('[') && value.endsWith(']')) {
		value = value.slice(1, -1).trim();
	}
	return value.replace(/\.+$/, '');
}

export function parseAllowedInternalHosts(raw?: string | null): Set<string> {
	if (!raw) {
		return new Set();
	}
	return new Set(
		raw
			.split(/[\s,]+/)
			.map((entry) => normalizeHostToken(entry))
			.filter(Boolean)
	);
}

function isDisallowedIpv4(ip: string): boolean {
	const parts = ip.split('.').map((octet) => Number(octet));
	if (parts.length !== 4 || parts.some((octet) => !Number.isInteger(octet) || octet < 0 || octet > 255)) {
		return true;
	}
	const [a, b, c] = parts;
	if (a === 0) return true; // 0.0.0.0/8 unspecified
	if (a === 10) return true; // 10.0.0.0/8 private
	if (a === 100 && b >= 64 && b <= 127) return true; // 100.64.0.0/10 shared/CGNAT
	if (a === 127) return true; // 127.0.0.0/8 loopback
	if (a === 169 && b === 254) return true; // 169.254.0.0/16 link-local / metadata
	if (a === 172 && b >= 16 && b <= 31) return true; // 172.16.0.0/12 private
	if (a === 192 && b === 0 && c === 0) return true; // 192.0.0.0/24 IETF protocol assignments
	if (a === 192 && b === 0 && c === 2) return true; // 192.0.2.0/24 TEST-NET-1
	if (a === 192 && b === 168) return true; // 192.168.0.0/16 private
	if (a === 198 && (b === 18 || b === 19)) return true; // 198.18.0.0/15 benchmarking
	if (a === 198 && b === 51 && c === 100) return true; // 198.51.100.0/24 TEST-NET-2
	if (a === 203 && b === 0 && c === 113) return true; // 203.0.113.0/24 TEST-NET-3
	if (a >= 224) return true; // 224.0.0.0/4 multicast and 240.0.0.0/4 reserved/broadcast
	return false;
}

function expandIpv6(ip: string): number[] | null {
	const zoneIndex = ip.indexOf('%');
	const addr = zoneIndex === -1 ? ip : ip.slice(0, zoneIndex);
	const doubleColonParts = addr.split('::');
	if (doubleColonParts.length > 2) {
		return null;
	}

	const parseSide = (side: string): number[] | null => {
		if (!side) return [];
		const tokens = side.split(':');
		const groups: number[] = [];
		for (let i = 0; i < tokens.length; i++) {
			const token = tokens[i];
			if (token.includes('.')) {
				if (i !== tokens.length - 1 || isIP(token) !== 4) {
					return null;
				}
				const octets = token.split('.').map((octet) => Number(octet));
				groups.push((octets[0] << 8) | octets[1], (octets[2] << 8) | octets[3]);
			} else {
				if (!/^[0-9a-f]{1,4}$/i.test(token)) {
					return null;
				}
				groups.push(Number.parseInt(token, 16));
			}
		}
		return groups;
	};

	const left = parseSide(doubleColonParts[0]);
	if (!left) return null;

	if (doubleColonParts.length === 1) {
		return left.length === 8 ? left : null;
	}

	const right = parseSide(doubleColonParts[1]);
	if (!right) return null;

	const missing = 8 - (left.length + right.length);
	if (missing < 1) {
		return null;
	}
	return [...left, ...new Array<number>(missing).fill(0), ...right];
}

function isDisallowedIpv6(ip: string): boolean {
	if (ip.includes('%')) {
		return true;
	}
	const groups = expandIpv6(ip);
	if (!groups) {
		return true;
	}
	const isAllZeroPrefix = groups.slice(0, 6).every((group) => group === 0);
	const isZeroExceptLast = isAllZeroPrefix && groups[6] === 0;
	if (isZeroExceptLast && (groups[7] === 0 || groups[7] === 1)) {
		return true; // :: unspecified or ::1 loopback
	}
	// IPv4-mapped (::ffff:0:0/96) or IPv4-compatible (::/96)
	const isIpv4Mapped =
		groups.slice(0, 5).every((group) => group === 0) && groups[5] === 0xffff;
	if (isIpv4Mapped || isAllZeroPrefix) {
		const embeddedIpv4 = [
			(groups[6] >> 8) & 0xff,
			groups[6] & 0xff,
			(groups[7] >> 8) & 0xff,
			groups[7] & 0xff
		].join('.');
		return isDisallowedIpv4(embeddedIpv4);
	}
	const first = groups[0];
	if ((first & 0xfe00) === 0xfc00) return true; // fc00::/7 unique local (private)
	if ((first & 0xffc0) === 0xfe80) return true; // fe80::/10 link-local
	if ((first & 0xffc0) === 0xfec0) return true; // fec0::/10 deprecated site-local
	if ((first & 0xff00) === 0xff00) return true; // ff00::/8 multicast
	if (first === 0x2001 && groups[1] === 0x0db8) return true; // 2001:db8::/32 documentation
	return false;
}

export function validateImapHost(
	rawHost: string,
	allowedInternalHostsRaw: string | undefined = process.env.EMAIL_ALLOWED_INTERNAL_HOSTS
): string {
	const trimmed = rawHost.trim();
	if (!trimmed) {
		throw new Error('IMAP host is required.');
	}
	if (/[\s/?#@\u0000-\u001f\u007f]/.test(trimmed) || trimmed.includes('://')) {
		throw new Error('IMAP host must be a valid hostname or IP address without a scheme or port.');
	}

	const isBracketed = trimmed.startsWith('[') && trimmed.endsWith(']');
	const unwrapped = isBracketed ? trimmed.slice(1, -1).trim() : trimmed;
	if (!unwrapped) {
		throw new Error('IMAP host is required.');
	}

	const normalized = normalizeHostToken(trimmed);
	const allowlist = parseAllowedInternalHosts(allowedInternalHostsRaw);
	const isAllowlisted = allowlist.has(normalized);

	const ipVersion = isIP(unwrapped);
	if (ipVersion === 4) {
		if (!isAllowlisted && isDisallowedIpv4(unwrapped)) {
			throw new Error(
				'IMAP host cannot target loopback, link-local, private, unspecified, or multicast IP addresses unless explicitly allowlisted.'
			);
		}
		return unwrapped;
	}
	if (ipVersion === 6) {
		if (!isAllowlisted && isDisallowedIpv6(unwrapped)) {
			throw new Error(
				'IMAP host cannot target loopback, link-local, private, unspecified, or multicast IP addresses unless explicitly allowlisted.'
			);
		}
		return unwrapped.toLowerCase();
	}

	if (isBracketed || unwrapped.includes(':') || unwrapped.includes('%')) {
		throw new Error('IMAP host must be a valid hostname or IP address without a port.');
	}

	if (normalized.length > 253) {
		throw new Error('IMAP hostname is too long.');
	}

	const labels = normalized.split('.');
	if (labels.some((label) => !DNS_LABEL.test(label))) {
		throw new Error('IMAP host must be a valid hostname or IP address.');
	}

	if (isAllowlisted) {
		return normalized;
	}

	if (labels.length < 2) {
		throw new Error(
			'Single-label internal IMAP hostnames are blocked by default. Use a fully qualified public hostname or allowlist it via EMAIL_ALLOWED_INTERNAL_HOSTS.'
		);
	}

	if (NUMERIC_OR_HEX_LABEL.test(labels[labels.length - 1])) {
		throw new Error('IMAP host must be a valid public hostname or canonical IP address.');
	}

	if (DISALLOWED_INTERNAL_SUFFIXES.some((suffix) => normalized.endsWith(suffix))) {
		throw new Error(
			'Local and internal IMAP hostnames are blocked by default. Allowlist them via EMAIL_ALLOWED_INTERNAL_HOSTS if required.'
		);
	}

	return normalized;
}
