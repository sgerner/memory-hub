# Personal infrastructure plan

The owner keeps sources, task history, access policy and recoverable state. Runtimes handle conversation, scheduling and model selection. A new client should require one credential, no direct database access and no copy of the mailbox.

1. Add a shared work register with versioned decisions, commitments, goals and handoffs. Preserve evidence and next actions. Add a separate bounded text workspace for deliverables with conflict detection.
2. Offer an optional private service with the same action contract over MCP and REST. Give each agent expiring, revocable grants. Separate search, reading, work, file, operations, and mail access. Keep credentials out of prompts. Never expose a general shell, arbitrary filesystem or send authority. Use the existing dashboard for reviewed sends.
3. Provide a portable CLI and stdio adapter, example runtime configurations and private-network deployment. Support hosted clients only through compatible authenticated transports. Keep a manual, redacted handoff path for unsupported clients.
4. Track calls without recording prompts or contents. Include outcome feedback, retrieval replay and an operational briefing. Verify state recovery. Evaluate alternate retrieval engines on the same evidence before adding permanent dependencies.
5. Deploy after merges. Verify grants, denial paths, source access, persistence and restore. Connect Hermes last and exercise discovery and real calls. Evaluate OpenClaw if Hermes cannot sustain the workflows. Keep automated work read-only and avoid unsolicited communications.

Acceptance requires distinguishing implemented features from enabled accounts, testing each transport and reporting inaccessible provider integrations. Future extensions should follow measured gaps in actual use.
