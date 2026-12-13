import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { validateImapHost } from './imap-host.ts';

describe('validateImapHost', () => {
	it('allows standard public IMAP hostnames and public IP literals', () => {
		assert.equal(validateImapHost('imap.gmail.com', ''), 'imap.gmail.com');
		assert.equal(validateImapHost('  IMAP.Fastmail.com.  ', ''), 'imap.fastmail.com');
		assert.equal(validateImapHost('imap.mail.me.com', ''), 'imap.mail.me.com');
		assert.equal(validateImapHost('93.184.216.34', ''), '93.184.216.34');
		assert.equal(
			validateImapHost('2606:2800:220:1:248:1893:25c8:1946', ''),
			'2606:2800:220:1:248:1893:25c8:1946'
		);
		assert.equal(
			validateImapHost('[2606:2800:220:1:248:1893:25c8:1946]', ''),
			'2606:2800:220:1:248:1893:25c8:1946'
		);
	});

	it('rejects loopback, private, link-local, unspecified, multicast, and reserved IPs', () => {
		const blockedIps = [
			'127.0.0.1',
			'127.255.255.254',
			'0.0.0.0',
			'10.0.0.1',
			'100.64.0.1',
			'169.254.169.254',
			'172.16.0.1',
			'172.31.255.254',
			'192.168.1.10',
			'224.0.0.1',
			'240.0.0.1',
			'::1',
			'[::1]',
			'::',
			'::ffff:127.0.0.1',
			'::ffff:169.254.169.254',
			'::ffff:10.0.0.5',
			'fc00::1',
			'fd12:3456::1',
			'fe80::1',
			'ff02::1',
			'127.1',
			'0177.0.0.1'
		];

		for (const ip of blockedIps) {
			assert.throws(() => validateImapHost(ip, ''), `Expected ${ip} to be rejected`);
		}
	});

	it('rejects single-label and internal-suffix hostnames by default', () => {
		const blockedHosts = [
			'localhost',
			'agentmemory',
			'memory-db',
			'ollama',
			'search-cache',
			'mail.localhost',
			'mail.local',
			'imap.internal',
			'bridge.localdomain'
		];

		for (const host of blockedHosts) {
			assert.throws(() => validateImapHost(host, ''), `Expected ${host} to be rejected`);
		}
	});

	it('rejects malformed host inputs with schemes, ports, or whitespace', () => {
		const malformed = [
			'',
			'   ',
			'imap://imap.gmail.com',
			'imap.gmail.com:993',
			'user@imap.gmail.com',
			'imap.gmail.com/INBOX',
			'imap gmail.com'
		];

		for (const host of malformed) {
			assert.throws(() => validateImapHost(host, ''), `Expected ${host} to be rejected`);
		}
	});

	it('permits explicitly allowlisted internal hosts and IPs', () => {
		const allowlist = '127.0.0.1, [::1], proton-bridge, mail.local, 192.168.1.25';
		assert.equal(validateImapHost('127.0.0.1', allowlist), '127.0.0.1');
		assert.equal(validateImapHost('::1', allowlist), '::1');
		assert.equal(validateImapHost('PROTON-BRIDGE', allowlist), 'proton-bridge');
		assert.equal(validateImapHost('mail.local', allowlist), 'mail.local');
		assert.equal(validateImapHost('192.168.1.25', allowlist), '192.168.1.25');
		assert.throws(() => validateImapHost('192.168.1.26', allowlist));
		assert.throws(() => validateImapHost('memory-db', allowlist));
	});
});
