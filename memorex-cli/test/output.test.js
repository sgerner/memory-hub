import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:http";
import { test } from "node:test";
import { promisify } from "node:util";
import { fileURLToPath } from "node:url";
import { countTokens } from "gpt-tokenizer/encoding/o200k_base";
import { contextBundle, render } from "../bin/output.js";

const cli = fileURLToPath(new URL("../bin/memorex.js", import.meta.url));
const hit = { category: "code", id: 2, summary: "🌎 中文 <|endoftext|> ".repeat(12) };
test("output respects the serialized o200k budget, preserves source keys and partial flags", async () => {
  for (const format of ["compact", "json", "text"]) {
    const output = await render({ results: [hit, hit], partial: true }, format, 85);
    assert.ok(countTokens(output + "\n", { disallowedSpecial: new Set() }) <= 85);
    if (format === "text") {
      assert.match(output, /partial results.*code\/2.*truncated/s);
    } else {
      const { results, partial, truncated } = JSON.parse(output);
      assert.ok(partial && truncated);
      assert.equal(results[0].id, 2);
      assert.ok(results[0].summary.endsWith("…"));
    }
  }
  await assert.rejects(render({ results: [hit] }, "compact", 1), /increase/);
  await assert.rejects(render({ document: "long".repeat(100) }, "json", 8), /increase --max-tokens to fit result metadata/);
  await assert.rejects(render({ unknown_payload: "long".repeat(100) }, "json", 8), /response exceeds --max-tokens/);
});

test("CLI context deduplicates in rank order and uses the selected gateway", async t => {
  const calls = [];
  const server = createServer(async (req, res) => {
    let data = "";
    for await (const chunk of req) data += chunk;
    calls.push([req.url, req.headers.authorization, JSON.parse(data)]);
    res.end(JSON.stringify({ results: [hit, hit], searched_categories: ["code"] }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const url = "http://127.0.0.1:" + server.address().port;
  const env = { PATH: process.env.PATH, MEMOREX_CONFIG: "/nonexistent/memorex/config.json",
    MEMOREX_TOKEN: "memory", MEMOREX_URL: url, HUB_AGENT_URL: url, HUB_AGENT_TOKEN: "personal" };
  const run = (...args) => promisify(execFile)(process.execPath, [cli, ...args], { env });
  const result = await run("context", "query", "--format", "json", "--project", "app");
  assert.equal(JSON.parse(result.stdout).results.length, 1);
  assert.equal(calls[0][2].project, "app");
  assert.equal(calls[0][1], "Bearer memory");
  const text = await run("context", "query", "--personal", "--category", "code", "--format", "text");
  assert.match(text.stdout, /^\[code\/2\]/);
  assert.deepEqual(calls[1], ["/tools/knowledge", "Bearer personal",
    { action: "search", args: { query: "query", category: "code", limit: 10 } }]);
  await assert.rejects(run("store", "test", "--max-tokens", "1"), /only available/);
  await assert.rejects(run("store", "test", "--format", "bad"), /invalid --format/);
  await assert.rejects(run("context", "query", "--personal", "--project", "app"), /does not support/);
  assert.equal(calls.length, 2);
});

test("textOutput renders row.explanation, top-level explanation, and incomplete categories", async () => {
  const envelope = {
    results: [
      {
        category: "agent",
        id: 10,
        recorded_at: "2026-08-01",
        summary: "Use migration scripts.",
        provenance: "codex",
        explanation: {
          matched_via: "hybrid",
          vector_score: 0.85,
          text_score: 0.9,
          hybrid_score: 0.864,
          cross_encoder_score: null,
          rerank_score: null,
          ranked_by: "hybrid",
        },
      },
      {
        category: "code",
        id: 11,
        summary: "Reranked hit.",
        explanation: {
          matched_via: "vector",
          hybrid_score: 0.61,
          cross_encoder_score: 0.914,
          rerank_score: 0.882,
          ranked_by: "cross_encoder",
        },
      },
    ],
    partial: true,
    failed_categories: ["emails"],
    timed_out_categories: ["docs", "notes"],
    explanation: {
      reranker_applied: true,
      lexical_timed_out: true,
      budget_timed_out: false,
      cache_hit: false,
      latency_ms: 42.5,
      dropped: {
        category_excluded: 0,
        inactive: 2,
        project_mismatch: 0,
        below_min_score: 1,
        duplicate_summary: 0,
        limit_trimmed: 0,
      },
    },
  };

  const text = await render(envelope, "text");
  const lines = text.split("\n");
  assert.equal(lines[0], "[partial results: failed: emails; timed_out: docs, notes]");
  assert.equal(
    lines[1],
    "[agent/10] 2026-08-01 Use migration scripts. codex (via=hybrid rank=hybrid score=0.864)",
  );
  assert.equal(
    lines[2],
    "[code/11] Reranked hit. (via=vector rank=cross_encoder score=0.882)",
  );
  assert.equal(
    lines[3],
    "[explain: reranker_applied, lexical_timed_out; dropped: inactive=2, below_min_score=1; latency=43ms]",
  );

  const emptyPartial = await render({
    results: [{ category: "code", id: 1, summary: "Fallback partial." }],
    partial: true,
    failed_categories: [],
    timed_out_categories: [],
  }, "text");
  assert.equal(emptyPartial.split("\n")[0], "[partial results]");
});

test("textOutput renders exact_name_pinned and grounding tokens with clamping and validation", async () => {
  const envelope = {
    results: [
      {
        category: "code",
        id: 4821,
        summary: "Exports formatScoreBreakdown.",
        explanation: {
          matched_via: "lexical",
          ranked_by: "hybrid",
          hybrid_score: 0.412,
          exact_name_pinned: true,
          grounded: true,
          grounding_coverage: 2 / 3,
        },
      },
      {
        category: "agent",
        id: 1094,
        summary: "Ungrounded hit.",
        explanation: {
          matched_via: "hybrid",
          ranked_by: "cross_encoder",
          rerank_score: 0.884,
          exact_name_pinned: false,
          grounded: false,
          grounding_coverage: 0,
        },
      },
      {
        category: "documents",
        id: 5,
        summary: "Grounded without coverage.",
        explanation: {
          matched_via: "vector",
          ranked_by: "hybrid",
          hybrid_score: 0.72,
          exact_name_pinned: null,
          grounded: true,
          grounding_coverage: null,
        },
      },
      {
        category: "obsidian",
        id: 6,
        summary: "Coverage without grounded boolean.",
        explanation: {
          matched_via: "lexical",
          ranked_by: "hybrid",
          hybrid_score: 0.5,
          grounded: null,
          grounding_coverage: 0.5,
        },
      },
      {
        category: "code",
        id: 7,
        summary: "Clamped coverage values.",
        explanation: {
          matched_via: "lexical",
          ranked_by: "hybrid",
          hybrid_score: 0.4,
          grounded: true,
          grounding_coverage: 1.5,
        },
      },
      {
        category: "code",
        id: 8,
        summary: "Negative coverage clamped to zero.",
        explanation: {
          matched_via: "lexical",
          ranked_by: "hybrid",
          hybrid_score: 0.3,
          grounded: false,
          grounding_coverage: -0.25,
        },
      },
      {
        category: "code",
        id: 9,
        summary: "Invalid types ignored.",
        explanation: {
          matched_via: "vector",
          ranked_by: "hybrid",
          hybrid_score: 0.65,
          exact_name_pinned: "true",
          grounded: "yes",
          grounding_coverage: Number.NaN,
        },
      },
    ],
  };

  const text = await render(envelope, "text");
  const lines = text.split("\n");
  assert.equal(
    lines[0],
    "[code/4821] Exports formatScoreBreakdown. (via=lexical rank=hybrid score=0.412 pinned=exact_name grounded=true(67%))",
  );
  assert.equal(
    lines[1],
    "[agent/1094] Ungrounded hit. (via=hybrid rank=cross_encoder score=0.884 grounded=false(0%))",
  );
  assert.equal(
    lines[2],
    "[documents/5] Grounded without coverage. (via=vector rank=hybrid score=0.72 grounded=true)",
  );
  assert.equal(
    lines[3],
    "[obsidian/6] Coverage without grounded boolean. (via=lexical rank=hybrid score=0.5 grounding=50%)",
  );
  assert.equal(
    lines[4],
    "[code/7] Clamped coverage values. (via=lexical rank=hybrid score=0.4 grounded=true(100%))",
  );
  assert.equal(
    lines[5],
    "[code/8] Negative coverage clamped to zero. (via=lexical rank=hybrid score=0.3 grounded=false(0%))",
  );
  assert.equal(
    lines[6],
    "[code/9] Invalid types ignored. (via=vector rank=hybrid score=0.65)",
  );

  // Token-budget rendering stays within budget with pinned + grounded explanations.
  const budgetedEnvelope = {
    results: [
      {
        category: "code",
        id: 4821,
        summary: "Exports formatScoreBreakdown for pinned recall hits.",
        explanation: {
          matched_via: "lexical",
          ranked_by: "hybrid",
          hybrid_score: 0.412,
          exact_name_pinned: true,
          grounded: true,
          grounding_coverage: 2 / 3,
        },
      },
      {
        category: "agent",
        id: 1094,
        summary: "Longer second hit that must be clipped to fit the remaining token budget cleanly. ".repeat(3),
        explanation: {
          matched_via: "hybrid",
          ranked_by: "cross_encoder",
          rerank_score: 0.884,
          grounded: false,
          grounding_coverage: 0,
        },
      },
    ],
  };
  const budget = 80;
  const budgetedText = await render(budgetedEnvelope, "text", budget);
  assert.ok(countTokens(budgetedText + "\n", { disallowedSpecial: new Set() }) <= budget);
  assert.match(
    budgetedText,
    /\[code\/4821\] Exports formatScoreBreakdown for pinned recall hits\. \(via=lexical rank=hybrid score=0\.412 pinned=exact_name grounded=true\(67%\)\)/,
  );
  assert.match(
    budgetedText,
    /\[agent\/1094\].*… \[clipped\] \(via=hybrid rank=cross_encoder score=0\.884 grounded=false\(0%\)\)/,
  );
});

test("contextBundle records context_dedup in cloned explanation.dropped without mutating input", () => {
  const originalDropped = { inactive: 1, duplicate_summary: 0 };
  const input = {
    results: [
      { category: "code", id: 1, summary: "first" },
      { category: "code", id: "1", summary: "duplicate string id" },
      { category: "agent", id: 2, summary: "second" },
      { category: "code", id: 1, summary: "duplicate number id" },
    ],
    explanation: {
      reranker_applied: false,
      dropped: originalDropped,
    },
  };

  const bundled = contextBundle(input);
  assert.equal(bundled.results.length, 2);
  assert.deepEqual(bundled.results.map(r => [r.category, r.id]), [["code", 1], ["agent", 2]]);
  assert.equal(bundled.explanation.dropped.context_dedup, 2);
  assert.equal(bundled.explanation.dropped.inactive, 1);
  assert.equal("context_dedup" in originalDropped, false);

  const plain = contextBundle({ results: input.results });
  assert.equal(plain.results.length, 2);
  assert.equal("explanation" in plain, false);
});

test("render records omitted_count, clipped, and explanation.dropped.token_budget within budget", async () => {
  const makeEnvelope = () => ({
    results: [
      {
        category: "agent",
        id: 1,
        summary: "First concise memory.",
        explanation: { matched_via: "hybrid", ranked_by: "hybrid", hybrid_score: 0.91 },
      },
      {
        category: "code",
        id: 2,
        summary: "Second longer memory that should be clipped to fit the remaining token budget cleanly. ".repeat(4),
        explanation: { matched_via: "vector", ranked_by: "hybrid", hybrid_score: 0.77 },
      },
      {
        category: "code",
        id: 3,
        summary: "Third memory that will be omitted by the token budget.",
        explanation: { matched_via: "lexical", ranked_by: "hybrid", hybrid_score: 0.55 },
      },
    ],
    explanation: {
      reranker_applied: false,
      lexical_timed_out: false,
      dropped: {
        category_excluded: 0,
        inactive: 1,
        limit_trimmed: 0,
      },
    },
  });

  const compactInput = makeEnvelope();
  const compactOut = await render(compactInput, "compact", 180);
  assert.ok(countTokens(compactOut + "\n", { disallowedSpecial: new Set() }) <= 180);
  const compactParsed = JSON.parse(compactOut);
  assert.equal(compactParsed.truncated, true);
  assert.equal(compactParsed.results.length, 2);
  assert.equal(compactParsed.omitted_count, 1);
  assert.equal(compactParsed.results[0].clipped, undefined);
  assert.equal(compactParsed.results[1].clipped, true);
  assert.ok(compactParsed.results[1].summary.endsWith("…"));
  assert.equal(compactParsed.explanation.dropped.token_budget, 1);
  assert.equal(compactParsed.explanation.dropped.inactive, 1);
  assert.equal("token_budget" in compactInput.explanation.dropped, false);

  const jsonOut = await render(makeEnvelope(), "json", 240);
  assert.ok(countTokens(jsonOut + "\n", { disallowedSpecial: new Set() }) <= 240);
  const jsonParsed = JSON.parse(jsonOut);
  assert.equal(jsonParsed.truncated, true);
  assert.equal(jsonParsed.results.length, 2);
  assert.equal(jsonParsed.omitted_count, 1);
  assert.equal(jsonParsed.results[1].clipped, true);
  assert.equal(jsonParsed.explanation.dropped.token_budget, 1);

  const textOut = await render(makeEnvelope(), "text", 85);
  assert.ok(countTokens(textOut + "\n", { disallowedSpecial: new Set() }) <= 85);
  assert.match(textOut, /\[agent\/1\] First concise memory\. \(via=hybrid rank=hybrid score=0\.91\)/);
  assert.match(textOut, /\[code\/2\].*… \[clipped\] \(via=vector rank=hybrid score=0\.77\)/);
  assert.match(textOut, /\[explain: dropped: inactive=1, token_budget=1\]/);
  assert.match(textOut, /\[truncated: omitted=1\]/);
});

test("render compacts explanation metadata in two stages under tight --max-tokens budgets", async () => {
  const gatewayEnvelope = () => ({
    results: [
      { category: "agent", id: 1, summary: "Keep database migrations scripted and reversible." },
      { category: "code", id: 2, summary: "Verify rollback paths in staging before deploying." },
    ],
    searched_categories: ["agent", "code"],
    explanation: {
      reranker_applied: true,
      lexical_timed_out: false,
      budget_timed_out: false,
      cache_hit: false,
      latency_ms: 18.4,
      scope: {
        profile: "coding",
        categories: ["agent", "code"],
        project: null,
        include_inactive: false,
        compact: true,
        limit: 10,
        candidate_limit: 40,
        metadata: null,
        filters: null,
        recency_decay: null,
        min_score: null,
      },
      dropped: {
        category_excluded: 0,
        inactive: 1,
        project_mismatch: 0,
        below_min_score: 0,
        duplicate_summary: 0,
        limit_trimmed: 0,
      },
    },
  });

  // Measure empty-results envelope sizes for full, stage-1 pruned, and stage-2 compacted.
  const base = gatewayEnvelope();
  const fullEmptyTokens = countTokens(
    JSON.stringify({
      ...base,
      results: [],
      truncated: true,
      omitted_count: 2,
      explanation: { ...base.explanation, dropped: { ...base.explanation.dropped, token_budget: 2 } },
    }) + "\n",
    { disallowedSpecial: new Set() },
  );
  const stage1EmptyTokens = countTokens(
    JSON.stringify({
      ...base,
      results: [],
      truncated: true,
      omitted_count: 2,
      explanation: {
        ...base.explanation,
        scope: {
          profile: "coding",
          categories: ["agent", "code"],
          include_inactive: false,
          compact: true,
          limit: 10,
          candidate_limit: 40,
        },
        dropped: { inactive: 1, token_budget: 2 },
      },
    }) + "\n",
    { disallowedSpecial: new Set() },
  );
  const stage2EmptyTokens = countTokens(
    JSON.stringify({
      ...base,
      results: [],
      truncated: true,
      omitted_count: 2,
      explanation: {
        reranker_applied: true,
        lexical_timed_out: false,
        budget_timed_out: false,
        cache_hit: false,
        latency_ms: 18.4,
        dropped: { inactive: 1, token_budget: 2 },
        compacted: true,
      },
    }) + "\n",
    { disallowedSpecial: new Set() },
  );
  assert.ok(stage2EmptyTokens < stage1EmptyTokens && stage1EmptyTokens < fullEmptyTokens);

  // Stage 1 budget: smaller than full empty envelope, large enough for pruned scope + dropped.
  const stage1Budget = fullEmptyTokens - 1;
  const stage1Out = await render(gatewayEnvelope(), "compact", stage1Budget);
  assert.ok(countTokens(stage1Out + "\n", { disallowedSpecial: new Set() }) <= stage1Budget);
  const stage1Parsed = JSON.parse(stage1Out);
  assert.equal(stage1Parsed.truncated, true);
  assert.ok("scope" in stage1Parsed.explanation);
  assert.equal("project" in stage1Parsed.explanation.scope, false);
  assert.equal("min_score" in stage1Parsed.explanation.scope, false);
  assert.equal("category_excluded" in stage1Parsed.explanation.dropped, false);
  assert.equal(stage1Parsed.explanation.dropped.inactive, 1);
  assert.equal(stage1Parsed.explanation.compacted, undefined);

  // Stage 2 budget: smaller than stage 1 empty envelope, large enough for compacted explanation.
  const stage2Budget = stage1EmptyTokens - 1;
  const stage2Out = await render(gatewayEnvelope(), "compact", stage2Budget);
  assert.ok(countTokens(stage2Out + "\n", { disallowedSpecial: new Set() }) <= stage2Budget);
  const stage2Parsed = JSON.parse(stage2Out);
  assert.equal(stage2Parsed.truncated, true);
  assert.equal("scope" in stage2Parsed.explanation, false);
  assert.equal(stage2Parsed.explanation.compacted, true);
  assert.equal(stage2Parsed.explanation.reranker_applied, true);
  assert.equal(stage2Parsed.explanation.dropped.inactive, 1);
  assert.equal(stage2Parsed.explanation.dropped.token_budget, stage2Parsed.omitted_count);

  // Impossibly tight budget: still throws the expected error.
  await assert.rejects(
    render(gatewayEnvelope(), "compact", stage2EmptyTokens - 1),
    /increase --max-tokens to fit result metadata/,
  );
});

test("textOutput surfaces lexical fallback, degraded flag, combined causes, and cleans category lists", async () => {
  const sampleHit = { category: "code", id: 7, summary: "Rollback runbook." };

  const lexicalOnly = await render({
    results: [sampleHit],
    embedding_fallback: true,
    degraded: true,
  }, "text");
  assert.equal(
    lexicalOnly.split("\n")[0],
    "[degraded results: lexical fallback (embeddings unavailable)]",
  );

  const lexicalWithPartial = await render({
    results: [sampleHit],
    partial: true,
    degraded: true,
    embedding_fallback: true,
    failed_categories: [],
    timed_out_categories: [],
  }, "text");
  assert.equal(
    lexicalWithPartial.split("\n")[0],
    "[partial results: lexical fallback (embeddings unavailable)]",
  );

  const degradedAlone = await render({
    results: [sampleHit],
    degraded: true,
  }, "text");
  assert.equal(degradedAlone.split("\n")[0], "[degraded results]");

  const degradedWithPartial = await render({
    results: [sampleHit],
    partial: true,
    degraded: true,
  }, "text");
  assert.equal(degradedWithPartial.split("\n")[0], "[partial results: degraded]");

  const combined = await render({
    results: [sampleHit],
    partial: true,
    degraded: true,
    embedding_fallback: true,
    failed_categories: ["emails", "", "  ", "emails", null, " code "],
    timed_out_categories: ["documents", "documents", "custom_source"],
  }, "text");
  assert.equal(
    combined.split("\n")[0],
    "[partial results: lexical fallback (embeddings unavailable); failed: emails, code; timed_out: documents, custom_source]",
  );

  const healthy = await render({
    results: [sampleHit],
    partial: false,
    degraded: false,
    embedding_fallback: false,
    failed_categories: [],
    timed_out_categories: [],
  }, "text");
  assert.equal(healthy, "[code/7] Rollback runbook.");
});

test("render enforces --max-tokens budget when degradation header is longer than [partial results]", async () => {
  const longEnvelope = {
    results: [
      { category: "agent", id: 1, summary: "First memory summary about deployment rollbacks and health checks." },
      { category: "code", id: 2, summary: "Second memory summary that is long enough to require clipping or omission under the token budget. ".repeat(3) },
      { category: "obsidian", id: 3, summary: "Third memory summary that will be omitted by the token budget." },
    ],
    partial: true,
    degraded: true,
    embedding_fallback: true,
    failed_categories: ["emails"],
    timed_out_categories: ["documents"],
  };

  const budget = 65;
  const output = await render(longEnvelope, "text", budget);
  assert.ok(countTokens(output + "\n", { disallowedSpecial: new Set() }) <= budget);
  const lines = output.split("\n");
  assert.equal(
    lines[0],
    "[partial results: lexical fallback (embeddings unavailable); failed: emails; timed_out: documents]",
  );
  assert.match(output, /\[clipped\]/);
  assert.match(output, /\[truncated: omitted=1\]/);

  // Too tight to fit even the degradation header + truncated footer should reject cleanly.
  await assert.rejects(
    render(longEnvelope, "text", 10),
    /increase --max-tokens to fit result metadata/,
  );
});

test("render fast-path returns output immediately when UTF-8 bytes + 1 fit budget", async () => {
  const small = { results: [{ category: "agent", id: 1, summary: "héllo world" }] };
  const text = await render(small, "compact", 200);
  assert.equal(text, JSON.stringify(small));
  assert.ok(Buffer.byteLength(text, "utf8") + 1 <= 200);

  // Exact byte-budget boundary still returns unmodified output.
  const exactBudget = Buffer.byteLength(text, "utf8") + 1;
  assert.equal(await render(small, "compact", exactBudget), text);
});

test("CLI recall --personal and context --personal forward --min-score and reject invalid values locally", async t => {
  const calls = [];
  const server = createServer(async (req, res) => {
    let data = "";
    for await (const chunk of req) data += chunk;
    calls.push([req.url, req.headers.authorization, JSON.parse(data)]);
    res.end(JSON.stringify({ results: [hit], searched_categories: ["code"] }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());

  const url = "http://127.0.0.1:" + server.address().port;
  const env = {
    PATH: process.env.PATH,
    MEMOREX_CONFIG: "/nonexistent/memorex/config.json",
    HUB_AGENT_URL: url,
    HUB_AGENT_TOKEN: "personal",
  };
  const run = (...args) => promisify(execFile)(process.execPath, [cli, ...args], { env });

  for (const [cmd, expectedLimit] of [["recall", 3], ["context", 10]]) {
    const start = calls.length;

    await run(cmd, "query", "--personal");
    assert.deepEqual(calls[start], [
      "/tools/knowledge",
      "Bearer personal",
      { action: "search", args: { query: "query", limit: expectedLimit } },
    ]);
    assert.equal("min_score" in calls[start][2].args, false);

    await run(cmd, "query", "--personal", "--min-score", "0.5");
    assert.deepEqual(calls[start + 1], [
      "/tools/knowledge",
      "Bearer personal",
      { action: "search", args: { query: "query", limit: expectedLimit, min_score: 0.5 } },
    ]);

    await run(cmd, "query", "--personal", "--min-score", "0");
    assert.deepEqual(calls[start + 2], [
      "/tools/knowledge",
      "Bearer personal",
      { action: "search", args: { query: "query", limit: expectedLimit, min_score: 0 } },
    ]);

    await run(cmd, "query", "--personal", "--min-score", "1");
    assert.deepEqual(calls[start + 3], [
      "/tools/knowledge",
      "Bearer personal",
      { action: "search", args: { query: "query", limit: expectedLimit, min_score: 1 } },
    ]);

    const sentBeforeErrors = calls.length;
    await assert.rejects(run(cmd, "query", "--personal", "--min-score", "-0.1"), /between 0 and 1/);
    await assert.rejects(run(cmd, "query", "--personal", "--min-score", "1.1"), /between 0 and 1/);
    await assert.rejects(run(cmd, "query", "--personal", "--min-score", "abc"), /number/);
    await assert.rejects(run(cmd, "query", "--personal", "--min-score", ""), /number/);
    await assert.rejects(run(cmd, "query", "--personal", "--min-score", "   "), /number/);
    await assert.rejects(run(cmd, "query", "--personal", "--project", "app"), /does not support --project/);
    await assert.rejects(run(cmd, "query", "--personal", "--recency-decay", "0.2"), /does not support --recency-decay/);
    await assert.rejects(run(cmd, "query", "--personal", "--filter", "tag:=:a"), /does not support --filter/);
    await assert.rejects(run(cmd, "query", "--personal", "--full"), /does not support --full/);
    assert.equal(calls.length, sentBeforeErrors);
  }
});

test("textOutput surfaces min_score and effective_min_score in explanation footer and omits zero/null", async () => {
  const sampleHit = {
    category: "agent",
    id: 42,
    summary: "Verify rollback scripts in staging.",
    explanation: { matched_via: "lexical", ranked_by: "hybrid", hybrid_score: 0.44 },
  };

  const withMinScore = await render({
    results: [sampleHit],
    explanation: {
      reranker_applied: true,
      scope: { min_score: 0.6 },
      dropped: { below_min_score: 2 },
    },
  }, "text");
  assert.equal(
    withMinScore.split("\n").at(-1),
    "[explain: reranker_applied; dropped: below_min_score=2; min_score=0.6]",
  );

  const withEffectiveFallback = await render({
    results: [sampleHit],
    degraded: true,
    embedding_fallback: true,
    explanation: {
      reranker_applied: false,
      embedding_fallback: true,
      scope: {
        min_score: 0.6,
        effective_min_score: 0.39,
        fallback_score_ceiling: 0.65,
      },
      dropped: { below_min_score: 2 },
    },
  }, "text");
  assert.equal(
    withEffectiveFallback.split("\n").at(-1),
    "[explain: embedding_fallback; dropped: below_min_score=2; min_score=0.6 (effective=0.39)]",
  );

  const withEqualEffective = await render({
    results: [sampleHit],
    explanation: {
      scope: { min_score: 0.6, effective_min_score: 0.6 },
    },
  }, "text");
  assert.equal(withEqualEffective.split("\n").at(-1), "[explain: min_score=0.6]");

  const withEffectiveOnly = await render({
    results: [sampleHit],
    explanation: {
      scope: { min_score: null, effective_min_score: 0.39 },
    },
  }, "text");
  assert.equal(withEffectiveOnly.split("\n").at(-1), "[explain: effective_min_score=0.39]");

  for (const scope of [
    { min_score: 0, effective_min_score: 0 },
    { min_score: null, effective_min_score: undefined },
    { min_score: -0.2, effective_min_score: Number.NaN },
    { min_score: Number.POSITIVE_INFINITY },
  ]) {
    const omitted = await render({
      results: [sampleHit],
      explanation: { scope },
    }, "text");
    assert.doesNotMatch(omitted, /\[explain:/);
  }
});

test("render stage-2 compaction drops scope thresholds from text explanation footer under tight budget", async () => {
  const makeEnvelope = () => ({
    results: [
      { category: "agent", id: 1, summary: "Keep database migrations scripted and reversible." },
      { category: "code", id: 2, summary: "Verify rollback paths in staging before deploying." },
    ],
    explanation: {
      embedding_fallback: true,
      scope: {
        min_score: 0.6,
        effective_min_score: 0.39,
        fallback_score_ceiling: 0.65,
      },
      dropped: { below_min_score: 2 },
    },
  });

  const fullFooterText = [
    "[explain: embedding_fallback; dropped: below_min_score=2, token_budget=2; min_score=0.6 (effective=0.39)]",
    "[truncated: omitted=2]",
  ].join("\n");
  const compactedFooterText = [
    "[explain: embedding_fallback, compacted; dropped: below_min_score=2, token_budget=2]",
    "[truncated: omitted=2]",
  ].join("\n");
  const fullTokens = countTokens(fullFooterText + "\n", { disallowedSpecial: new Set() });
  const compactedTokens = countTokens(compactedFooterText + "\n", { disallowedSpecial: new Set() });
  assert.ok(compactedTokens < fullTokens);

  const output = await render(makeEnvelope(), "text", fullTokens - 1);
  assert.ok(countTokens(output + "\n", { disallowedSpecial: new Set() }) <= fullTokens - 1);
  assert.equal(output, compactedFooterText);
});

test("textOutput renders explanation.focus diagnostics, omits zero drops, and skips invalid focus objects", async () => {
  const sampleHit = {
    category: "agent",
    id: 12,
    summary: "Invoice migration checklist.",
    explanation: { matched_via: "hybrid", ranked_by: "hybrid", hybrid_score: 0.81 },
  };

  const fullFocus = await render({
    results: [sampleHit],
    explanation: {
      reranker_applied: true,
      scope: { min_score: 0.5 },
      dropped: { inactive: 1, limit_trimmed: 0 },
      focus: {
        candidates: 6,
        selected: 2,
        depth: 2,
        depth_cap: 3,
        budget_bytes: 1200,
        used_bytes: 480,
        semantic: false,
        rating_adjusted: true,
        dropped: {
          depth_cap: 0,
          lexical_mismatch: 2,
          byte_budget: 1,
          session_dedup: 1,
        },
      },
    },
  }, "text");
  assert.equal(
    fullFocus.split("\n").at(-1),
    "[explain: reranker_applied; dropped: inactive=1; min_score=0.5; focus: selected=2/6, bytes=480/1200, depth_cap=3, rating_adjusted (dropped: lexical_mismatch=2, byte_budget=1, session_dedup=1)]",
  );

  const zeroDropsFocus = await render({
    results: [sampleHit],
    explanation: {
      focus: {
        candidates: 4,
        selected: 0,
        depth_cap: 0,
        budget_bytes: 1200,
        used_bytes: 0,
        rating_adjusted: false,
        dropped: {
          depth_cap: 0,
          lexical_mismatch: 0,
          byte_budget: 0,
          session_dedup: 0,
        },
      },
    },
  }, "text");
  assert.equal(
    zeroDropsFocus.split("\n").at(-1),
    "[explain: focus: selected=0/4, bytes=0/1200, depth_cap=0]",
  );

  const partialFocus = await render({
    results: [sampleHit],
    explanation: {
      focus: {
        selected: 1,
        budget_bytes: 800,
        dropped: { byte_budget: 2, session_dedup: null },
      },
    },
  }, "text");
  assert.equal(
    partialFocus.split("\n").at(-1),
    "[explain: focus: selected=1, budget_bytes=800 (dropped: byte_budget=2)]",
  );

  const dropsOnlyFocus = await render({
    results: [sampleHit],
    explanation: {
      focus: {
        dropped: { depth_cap: 3, lexical_mismatch: 0 },
      },
    },
  }, "text");
  assert.equal(
    dropsOnlyFocus.split("\n").at(-1),
    "[explain: focus: dropped: depth_cap=3]",
  );

  for (const focus of [
    null,
    {},
    {
      candidates: null,
      selected: Number.NaN,
      used_bytes: Number.POSITIVE_INFINITY,
      budget_bytes: -10,
      depth_cap: undefined,
      rating_adjusted: false,
      dropped: { depth_cap: 0, lexical_mismatch: null, byte_budget: Number.NaN, session_dedup: 0 },
    },
  ]) {
    const omitted = await render({
      results: [sampleHit],
      explanation: { focus },
    }, "text");
    assert.doesNotMatch(omitted, /\[explain:/);
  }
});

test("render compacts explanation.focus in two stages under tight --max-tokens budgets", async () => {
  const makeEnvelope = () => ({
    results: [
      { category: "agent", id: 1, summary: "Keep database migrations scripted and reversible." },
      { category: "code", id: 2, summary: "Verify rollback paths in staging before deploying." },
    ],
    explanation: {
      reranker_applied: true,
      scope: {
        profile: "personal",
        project: null,
        min_score: 0.5,
      },
      dropped: {
        inactive: 1,
        limit_trimmed: 0,
      },
      focus: {
        candidates: 5,
        selected: 0,
        depth: 2,
        depth_cap: 3,
        budget_bytes: 1200,
        used_bytes: 0,
        rating_adjusted: false,
        dropped: {
          depth_cap: 0,
          lexical_mismatch: 2,
          byte_budget: 0,
          session_dedup: null,
        },
      },
    },
  });

  const base = makeEnvelope();
  const fullEmptyTokens = countTokens(
    JSON.stringify({
      ...base,
      results: [],
      truncated: true,
      omitted_count: 2,
      explanation: { ...base.explanation, dropped: { ...base.explanation.dropped, token_budget: 2 } },
    }) + "\n",
    { disallowedSpecial: new Set() },
  );
  const stage1EmptyTokens = countTokens(
    JSON.stringify({
      ...base,
      results: [],
      truncated: true,
      omitted_count: 2,
      explanation: {
        ...base.explanation,
        scope: { profile: "personal", min_score: 0.5 },
        dropped: { inactive: 1, token_budget: 2 },
        focus: {
          ...base.explanation.focus,
          dropped: { lexical_mismatch: 2 },
        },
      },
    }) + "\n",
    { disallowedSpecial: new Set() },
  );
  const stage2EmptyTokens = countTokens(
    JSON.stringify({
      ...base,
      results: [],
      truncated: true,
      omitted_count: 2,
      explanation: {
        reranker_applied: true,
        dropped: { inactive: 1, token_budget: 2 },
        compacted: true,
      },
    }) + "\n",
    { disallowedSpecial: new Set() },
  );
  assert.ok(stage2EmptyTokens < stage1EmptyTokens && stage1EmptyTokens < fullEmptyTokens);

  // Stage 1: prunes zero/null entries in focus.dropped without mutating input or dropping valid 0 metrics.
  const input1 = makeEnvelope();
  const stage1Out = await render(input1, "compact", fullEmptyTokens - 1);
  assert.ok(countTokens(stage1Out + "\n", { disallowedSpecial: new Set() }) <= fullEmptyTokens - 1);
  const stage1Parsed = JSON.parse(stage1Out);
  assert.equal("focus" in stage1Parsed.explanation, true);
  assert.equal(stage1Parsed.explanation.focus.selected, 0);
  assert.equal(stage1Parsed.explanation.focus.used_bytes, 0);
  assert.deepEqual(stage1Parsed.explanation.focus.dropped, { lexical_mismatch: 2 });
  assert.equal(stage1Parsed.explanation.compacted, undefined);
  assert.equal(input1.explanation.focus.dropped.depth_cap, 0);

  // Stage 2: drops focus alongside scope and sets compacted=true.
  const stage2Out = await render(makeEnvelope(), "compact", stage1EmptyTokens - 1);
  assert.ok(countTokens(stage2Out + "\n", { disallowedSpecial: new Set() }) <= stage1EmptyTokens - 1);
  const stage2Parsed = JSON.parse(stage2Out);
  assert.equal("scope" in stage2Parsed.explanation, false);
  assert.equal("focus" in stage2Parsed.explanation, false);
  assert.equal(stage2Parsed.explanation.compacted, true);

  // Text mode stage 2: drops focus and scope from explanation footer under tight budget.
  const fullTextFooter = [
    "[explain: reranker_applied; dropped: inactive=1, token_budget=2; min_score=0.5, profile=personal; focus: selected=0/5, bytes=0/1200, depth_cap=3 (dropped: lexical_mismatch=2)]",
    "[truncated: omitted=2]",
  ].join("\n");
  const compactedTextFooter = [
    "[explain: reranker_applied, compacted; dropped: inactive=1, token_budget=2]",
    "[truncated: omitted=2]",
  ].join("\n");
  const fullTextTokens = countTokens(fullTextFooter + "\n", { disallowedSpecial: new Set() });
  const compactedTextTokens = countTokens(compactedTextFooter + "\n", { disallowedSpecial: new Set() });
  assert.ok(compactedTextTokens < fullTextTokens);

  const textStage2 = await render(makeEnvelope(), "text", compactedTextTokens);
  assert.ok(countTokens(textStage2 + "\n", { disallowedSpecial: new Set() }) <= compactedTextTokens);
  assert.equal(textStage2, compactedTextFooter);

  const textStage2WithHits = await render(makeEnvelope(), "text", fullTextTokens - 1);
  assert.ok(countTokens(textStage2WithHits + "\n", { disallowedSpecial: new Set() }) <= fullTextTokens - 1);
  assert.match(textStage2WithHits, /\[explain: reranker_applied, compacted; dropped: inactive=1/);
  assert.doesNotMatch(textStage2WithHits, /focus:/);
});

test("textOutput formats full recall rows with document/content and preserves non-hit fallback", async () => {
  const fullEnvelope = {
    results: [
      {
        category: "agent",
        id: 101,
        document: "Line one\n\t  line two   with   spaces.",
        metadata: { recorded_at: "2026-08-15", provenance: "codex", project: "memory-hub" },
        explanation: {
          matched_via: "hybrid",
          ranked_by: "cross_encoder",
          rerank_score: 0.912,
        },
      },
      {
        category: "documents",
        memory_id: "doc-7",
        content: "  Quarterly\r\nreview notes  ",
        explanation: {
          matched_via: "lexical",
          ranked_by: "hybrid",
          hybrid_score: 0.64,
        },
      },
    ],
    partial: true,
    failed_categories: ["emails"],
    truncated: true,
    omitted_count: 1,
    explanation: {
      reranker_applied: true,
      dropped: { inactive: 1 },
    },
  };

  const text = await render(fullEnvelope, "text");
  const lines = text.split("\n");
  assert.equal(lines[0], "[partial results: failed: emails]");
  assert.equal(
    lines[1],
    "[agent/101] 2026-08-15 Line one line two with spaces. codex (via=hybrid rank=cross_encoder score=0.912)",
  );
  assert.equal(
    lines[2],
    "[documents/doc-7] Quarterly review notes (via=lexical rank=hybrid score=0.64)",
  );
  assert.equal(lines[3], "[explain: reranker_applied; dropped: inactive=1]");
  assert.equal(lines[4], "[truncated: omitted=1]");

  // JSON and compact output remain unchanged for full recall envelopes.
  assert.deepEqual(JSON.parse(await render(fullEnvelope, "json")), fullEnvelope);
  assert.deepEqual(JSON.parse(await render(fullEnvelope, "compact")), fullEnvelope);

  // Non-hit objects still fall back to raw key-value lines.
  const nonHit = await render({ status: "ok", results: [{ foo: "bar" }] }, "text");
  assert.equal(nonHit, 'status: ok\nresults: [{"foo":"bar"}]');
});

test("CLI recall --full --explain --format text formats full hits and explanation footer end-to-end", async t => {
  const calls = [];
  const server = createServer(async (req, res) => {
    let data = "";
    for await (const chunk of req) data += chunk;
    calls.push([req.url, JSON.parse(data)]);
    res.end(JSON.stringify({
      results: [
        {
          category: "code",
          id: 55,
          document: "export function formatFocus() {\n  return 'ok';\n}",
          metadata: { recorded_at: "2026-09-01", provenance: "repo/output.js" },
          explanation: {
            matched_via: "hybrid",
            ranked_by: "hybrid",
            hybrid_score: 0.875,
          },
        },
      ],
      searched_categories: ["code"],
      explanation: {
        reranker_applied: false,
        scope: { min_score: 0.4 },
        dropped: { below_min_score: 2 },
      },
    }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());

  const url = "http://127.0.0.1:" + server.address().port;
  const env = {
    PATH: process.env.PATH,
    MEMOREX_CONFIG: "/nonexistent/memorex/config.json",
    MEMOREX_TOKEN: "memory",
    MEMOREX_URL: url,
  };
  const run = (...args) => promisify(execFile)(process.execPath, [cli, ...args], { env });

  const result = await run("recall", "formatFocus", "--category", "code", "--full", "--explain", "--format", "text");
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], "/v1/recall");
  assert.equal(calls[0][1].compact, false);
  assert.equal(calls[0][1].explain, true);
  assert.equal(
    result.stdout.trim(),
    [
      "[code/55] 2026-09-01 export function formatFocus() { return 'ok'; } repo/output.js (via=hybrid rank=hybrid score=0.875)",
      "[explain: dropped: below_min_score=2; min_score=0.4]",
    ].join("\n"),
  );
});

test("textOutput renders rank=grounding_coverage and grounding explain footer with ungrounded drops", async () => {
  const coverageEnvelope = {
    results: [
      {
        category: "agent",
        id: 3,
        summary: "The reflection worker writes durable memory after each review cycle.",
        explanation: {
          matched_via: "hybrid",
          ranked_by: "grounding_coverage",
          hybrid_score: 0.5,
          grounded: true,
          grounding_coverage: 1.0,
        },
      },
      {
        category: "agent",
        id: 2,
        summary: "Memory care tips for a better night of sleep.",
        explanation: {
          matched_via: "lexical",
          ranked_by: "grounding_coverage",
          hybrid_score: 0.3,
          grounded: true,
          grounding_coverage: 1 / 3,
        },
      },
    ],
    explanation: {
      reranker_applied: false,
      grounding_coverage_ranked: true,
      grounding_partitioned: false,
      dropped: {
        ungrounded: 1,
        inactive: 0,
      },
    },
  };

  const coverageText = await render(coverageEnvelope, "text");
  const lines = coverageText.split("\n");
  assert.equal(
    lines[0],
    "[agent/3] The reflection worker writes durable memory after each review cycle. (via=hybrid rank=grounding_coverage score=0.5 grounded=true(100%))",
  );
  assert.equal(
    lines[1],
    "[agent/2] Memory care tips for a better night of sleep. (via=lexical rank=grounding_coverage score=0.3 grounded=true(33%))",
  );
  assert.equal(lines[2], "[explain: grounding_coverage_ranked; dropped: ungrounded=1]");

  const partitionedEnvelope = {
    results: [
      {
        category: "agent",
        id: 3,
        summary: "The reflection worker writes durable memory after each review cycle.",
        explanation: {
          matched_via: "hybrid",
          ranked_by: "cross_encoder",
          rerank_score: 0.731,
          grounded: true,
          grounding_coverage: 1.0,
        },
      },
    ],
    explanation: {
      reranker_applied: true,
      grounding_coverage_ranked: false,
      grounding_partitioned: true,
      dropped: {
        ungrounded: 0,
      },
    },
  };
  const partitionedText = await render(partitionedEnvelope, "text");
  assert.equal(
    partitionedText.split("\n").at(-1),
    "[explain: reranker_applied, grounding_partitioned]",
  );
});

test("textOutput formats history value.items with lifecycle status, actor, reason, and legacy fallbacks", async () => {
  const historyPayload = {
    items: [
      {
        category: "agent",
        id: "mem_v0",
        lifecycle_status: "archived",
        recorded_at: "2026-10-12",
        summary: "Legacy revision without actor or reason",
      },
      {
        category: "agent",
        id: "mem_v1",
        lifecycle_status: "forgotten",
        recorded_at: "2026-11-01",
        summary: "Forgotten revision",
        created_by: "codex",
        modified_by: "sgerner",
        lifecycle_reason: "Outdated credential reference",
      },
      {
        category: "agent",
        id: "mem_v2",
        lifecycle_status: "archived",
        recorded_at: "2026-11-29",
        summary: "Superseded revision with reason only",
        lifecycle_reason: "Superseded by shorter TTL policy",
      },
      {
        category: "agent",
        id: "mem_v3",
        lifecycle_status: "active",
        recorded_at: "2026-12-10",
        summary: "Active revision with created_by only",
        created_by: "codex",
      },
      {
        category: "agent",
        id: "mem_v4",
        lifecycle_status: "active",
        recorded_at: "2026-12-18",
        summary: "Restored active revision",
        created_by: "codex",
        modified_by: "dashboard",
        lifecycle_reason: "Restored after confirming rotation support",
      },
    ],
    truncated: true,
  };

  const text = await render(historyPayload, "text");
  assert.deepEqual(text.split("\n"), [
    "[agent/mem_v0] 2026-10-12 [archived] Legacy revision without actor or reason",
    "[agent/mem_v1] 2026-11-01 [forgotten] Forgotten revision (by sgerner: Outdated credential reference)",
    "[agent/mem_v2] 2026-11-29 [archived] Superseded revision with reason only (Superseded by shorter TTL policy)",
    "[agent/mem_v3] 2026-12-10 [active] Active revision with created_by only (by codex)",
    "[agent/mem_v4] 2026-12-18 [active] Restored active revision (by dashboard: Restored after confirming rotation support)",
    "[truncated]",
  ]);

  assert.equal(await render({ items: [] }, "text"), "No results");
  assert.equal(await render({ items: [], broken_link: true }, "text"), "[broken history link]");
});

test("textOutput prefers lifecycle_actor over modified_by and created_by in history items", async () => {
  const historyPayload = {
    items: [
      {
        category: "agent",
        id: "mem_restored_patched",
        lifecycle_status: "active",
        recorded_at: "2026-12-18",
        summary: "Restored then patched",
        created_by: "codex",
        modified_by: "bob",
        lifecycle_actor: "alice",
        lifecycle_reason: "Still needed",
      },
      {
        category: "agent",
        id: "mem_archived_patched",
        lifecycle_status: "archived",
        recorded_at: "2026-12-19",
        summary: "Archived then patched",
        created_by: "codex",
        modified_by: "bob",
        lifecycle_actor: "alice",
        lifecycle_reason: "Replaced by v2",
      },
      {
        category: "agent",
        id: "mem_forgotten_patched",
        lifecycle_status: "forgotten",
        recorded_at: "2026-12-20",
        summary: "Forgotten then patched",
        created_by: "codex",
        modified_by: "bob",
        lifecycle_actor: "alice",
        lifecycle_reason: "Leaked token",
      },
      {
        category: "agent",
        id: "mem_active_patched",
        lifecycle_status: "active",
        recorded_at: "2026-12-21",
        summary: "Active patched without restore",
        created_by: "codex",
        modified_by: "bob",
      },
    ],
  };

  const text = await render(historyPayload, "text");
  assert.deepEqual(text.split("\n"), [
    "[agent/mem_restored_patched] 2026-12-18 [active] Restored then patched (by alice: Still needed)",
    "[agent/mem_archived_patched] 2026-12-19 [archived] Archived then patched (by alice: Replaced by v2)",
    "[agent/mem_forgotten_patched] 2026-12-20 [forgotten] Forgotten then patched (by alice: Leaked token)",
    "[agent/mem_active_patched] 2026-12-21 [active] Active patched without restore (by bob)",
  ]);
});

test("render finds maximal hit prefix and clip on large 200-hit envelopes across formats", async () => {
  const opts = { disallowedSpecial: new Set() };
  const makeLargeEnvelope = () => ({
    results: Array.from({ length: 200 }, (_, i) => ({
      category: "agent",
      id: i + 1,
      recorded_at: "2026-12-01",
      summary: `Hit ${i + 1}: token_${i * 13 + 7} validates schema migration step ${i + 1} with rollback checks.`,
      explanation: { matched_via: "hybrid", ranked_by: "hybrid", hybrid_score: 0.85 },
    })),
    explanation: { reranker_applied: false, dropped: { inactive: 2 } },
  });

  for (const format of ["compact", "json", "text"]) {
    const full = await render(makeLargeEnvelope(), format);
    const fullTokens = countTokens(full + "\n", opts);
    for (const budget of [
      Math.floor(fullTokens * 0.05),
      Math.floor(fullTokens * 0.5),
      fullTokens - 15,
    ]) {
      const output = await render(makeLargeEnvelope(), format, budget);
      const tokens = countTokens(output + "\n", opts);
      assert.ok(tokens <= budget, `${format} budget=${budget}: ${tokens} > ${budget}`);

      if (format === "text") {
        assert.match(output, /\[truncated(?:: omitted=\d+)?\]$/);
      } else {
        const parsed = JSON.parse(output);
        assert.equal(parsed.truncated, true);
        assert.equal(parsed.omitted_count, 200 - parsed.results.length);
        assert.equal(parsed.explanation.dropped.token_budget, parsed.omitted_count);
        assert.ok(parsed.results.length > 0 && parsed.results.length <= 200);

        // Verify maximality: adding one more char (if clipped) or the next whole hit exceeds budget.
        const last = parsed.results.at(-1);
        const raw = makeLargeEnvelope();
        const nextPayload = structuredClone(parsed);
        if (last.clipped) {
          const origChars = [...raw.results[parsed.results.length - 1].summary];
          const keptLen = [...last.summary].length - 1; // exclude trailing "…"
          assert.ok(keptLen >= 1 && keptLen < origChars.length);
          nextPayload.results[nextPayload.results.length - 1] = {
            ...raw.results[parsed.results.length - 1],
            summary: origChars.slice(0, keptLen + 1).join("") + "…",
            clipped: true,
          };
        } else if (parsed.results.length < 200) {
          nextPayload.results.push(raw.results[parsed.results.length]);
          nextPayload.omitted_count = 200 - nextPayload.results.length;
          nextPayload.explanation.dropped.token_budget = nextPayload.omitted_count;
        }
        const nextStr = JSON.stringify(nextPayload, null, format === "json" ? 2 : 0);
        assert.ok(
          countTokens(nextStr + "\n", opts) > budget,
          `${format} budget=${budget}: expected next candidate to exceed budget`,
        );
      }
    }
  }

  // Full document hits clip the boundary hit rather than dropping it whole.
  const fullHits = {
    results: Array.from({ length: 20 }, (_, i) => ({
      category: "code",
      id: i + 1,
      document: `export function fn${i}() { return ${i}; } // padding ${"x".repeat(60)}`,
    })),
  };
  const fullHitsStr = await render(fullHits, "compact");
  const halfBudget = Math.floor(countTokens(fullHitsStr + "\n", opts) * 0.5);
  const boundedFull = JSON.parse(await render(fullHits, "compact", halfBudget));
  assert.equal(boundedFull.truncated, true);
  assert.ok(boundedFull.results.length > 0 && boundedFull.results.length < 20);
  assert.equal(boundedFull.results.slice(0, -1).every(r => r.clipped === undefined), true);
  const clippedBoundary = boundedFull.results.at(-1);
  assert.equal(clippedBoundary.clipped, true);
  assert.ok(clippedBoundary.document.endsWith("…"));
  assert.ok(clippedBoundary.document.length < fullHits.results[boundedFull.results.length - 1].document.length);
  assert.equal(boundedFull.omitted_count, 20 - boundedFull.results.length);
});

test("CLI validates numeric flags for --importance, --confidence, --recency-decay, and --offset locally", async t => {
  const calls = [];
  const server = createServer(async (req, res) => {
    let data = "";
    for await (const chunk of req) data += chunk;
    calls.push([req.method, req.url, data ? JSON.parse(data) : null]);
    if (req.url === "/v1/memories") {
      res.end(JSON.stringify({ id: "mem-1", category: "agent", status: "active" }));
    } else if (req.url.startsWith("/v1/memories/agent/1/read")) {
      res.end(JSON.stringify({ id: "1", category: "agent", content: "hello", offset: 0, limit: 4000, total_chars: 5 }));
    } else if (req.url.startsWith("/v1/memories/agent?")) {
      res.end(JSON.stringify({ items: [], total: 0 }));
    } else {
      res.end(JSON.stringify({ results: [hit], searched_categories: ["agent"] }));
    }
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());

  const url = "http://127.0.0.1:" + server.address().port;
  const env = {
    PATH: process.env.PATH,
    MEMOREX_CONFIG: "/nonexistent/memorex/config.json",
    MEMOREX_URL: url,
    MEMOREX_TOKEN: "memory",
  };
  const run = (...args) => promisify(execFile)(process.execPath, [cli, ...args], { env });

  // Omitted --importance / --confidence preserve gateway defaults (keys absent)
  await run("store", "default note");
  assert.equal("importance" in calls.at(-1)[2], false);
  assert.equal("confidence" in calls.at(-1)[2], false);

  // Valid boundary values including "0" and "1" succeed
  await run("store", "zero note", "--importance", "0", "--confidence", "0");
  assert.equal(calls.at(-1)[2].importance, 0);
  assert.equal(calls.at(-1)[2].confidence, 0);

  await run("store", "unit note", "--importance", "1", "--confidence", "0.5");
  assert.equal(calls.at(-1)[2].importance, 1);
  assert.equal(calls.at(-1)[2].confidence, 0.5);

  // Valid --recency-decay and omitted --recency-decay succeed
  await run("recall", "query");
  assert.equal("recency_decay" in calls.at(-1)[2], false);

  await run("recall", "query", "--recency-decay", "7");
  assert.equal(calls.at(-1)[2].recency_decay, 7);

  await run("context", "query", "--recency-decay", "0.5");
  assert.equal(calls.at(-1)[2].recency_decay, 0.5);

  // Valid --offset "0" succeeds on read and list
  await run("read", "agent", "1", "--offset", "0");
  assert.match(calls.at(-1)[1], /offset=0/);

  await run("list", "agent", "--offset", "0");
  assert.match(calls.at(-1)[1], /offset=0/);

  const sentBeforeErrors = calls.length;

  // Invalid --importance and --confidence reject locally without sending requests
  for (const flag of ["--importance", "--confidence"]) {
    await assert.rejects(run("store", "bad", flag, ""), /must be a number/);
    await assert.rejects(run("store", "bad", flag, "   "), /must be a number/);
    await assert.rejects(run("store", "bad", flag, "abc"), /must be a number/);
    await assert.rejects(run("store", "bad", flag, "NaN"), /must be a number/);
    await assert.rejects(run("store", "bad", flag, "Infinity"), /must be a number/);
    await assert.rejects(run("store", "bad", flag, "-0.1"), /between 0 and 1/);
    await assert.rejects(run("store", "bad", flag, "1.1"), /between 0 and 1/);
  }

  // Invalid --recency-decay rejects locally without sending requests
  for (const cmd of ["recall", "context"]) {
    await assert.rejects(run(cmd, "query", "--recency-decay", ""), /must be a number/);
    await assert.rejects(run(cmd, "query", "--recency-decay", "   "), /must be a number/);
    await assert.rejects(run(cmd, "query", "--recency-decay", "abc"), /must be a number/);
    await assert.rejects(run(cmd, "query", "--recency-decay", "NaN"), /must be a number/);
    await assert.rejects(run(cmd, "query", "--recency-decay", "Infinity"), /must be a number/);
    await assert.rejects(run(cmd, "query", "--recency-decay", "0"), /greater than 0/);
    await assert.rejects(run(cmd, "query", "--recency-decay", "-7"), /greater than 0/);
  }

  // Invalid --offset rejects locally without sending requests
  await assert.rejects(run("read", "agent", "1", "--offset", ""), /must be a number/);
  await assert.rejects(run("read", "agent", "1", "--offset", "   "), /must be a number/);
  await assert.rejects(run("read", "agent", "1", "--offset", "abc"), /must be a number/);
  await assert.rejects(run("read", "agent", "1", "--offset", "-1"), /integer between 0/);
  await assert.rejects(run("list", "agent", "--offset", ""), /must be a number/);
  await assert.rejects(run("list", "agent", "--offset", "   "), /must be a number/);

  assert.equal(calls.length, sentBeforeErrors);
});

test("textOutput prints indented diff lines and [diff clipped] for history items with diff", async () => {
  const payload = {
    items: [
      {
        category: "agent",
        id: "v1",
        lifecycle_status: "archived",
        recorded_at: "2026-10-12",
        summary: "Initial policy",
      },
      {
        category: "agent",
        id: "v2",
        lifecycle_status: "active",
        recorded_at: "2026-11-01",
        summary: "Updated policy",
        diff: "--- agent/v1\n+++ agent/v2\n@@ -1 +1 @@\n-old\n+new",
        diff_clipped: true,
      },
    ],
  };

  const text = await render(payload, "text");
  assert.deepEqual(text.split("\n"), [
    "[agent/v1] 2026-10-12 [archived] Initial policy",
    "[agent/v2] 2026-11-01 [active] Updated policy",
    "  --- agent/v1",
    "  +++ agent/v2",
    "  @@ -1 +1 @@",
    "  -old",
    "  +new",
    "  [diff clipped]",
  ]);
});

test("history text marks a clipped source even when no diff lines are visible", async () => {
  const output = await render({ items: [{ category: "agent", id: "2", summary: "same prefix", diff_clipped: true }] }, "text");
  assert.match(output, /\[diff clipped\]/);
});

test("textOutput renders active explanation.scope fields and latency_ms and suppresses empty/invalid values", async () => {
  const sampleHit = {
    category: "code",
    id: 77,
    summary: "Keep schema migrations reversible.",
    explanation: { matched_via: "hybrid", ranked_by: "cross_encoder_recency", rerank_score: 0.812 },
  };

  const fullScope = await render({
    results: [sampleHit],
    explanation: {
      reranker_applied: true,
      latency_ms: 84.6,
      scope: {
        profile: "coding",
        categories: ["agent", "code", "agent", "  "],
        project: "memory-hub",
        include_inactive: true,
        min_score: 0.6,
        effective_min_score: 0.39,
        filters: [
          { key: "tag", op: "=", value: "ops" },
          { key: "importance", op: ">=", value: 0.8 },
          { key: "source", op: "in", value: ["ci", "manual"] },
          { key: "", op: "=", value: "ignored" },
        ],
        metadata: {
          env: "prod",
          owner: "platform",
          empty: "   ",
          nil: null,
        },
      },
      dropped: { inactive: 1 },
    },
  }, "text");
  assert.equal(
    fullScope.split("\n").at(-1),
    "[explain: reranker_applied; dropped: inactive=1; min_score=0.6 (effective=0.39), profile=coding, categories=agent,code, project=memory-hub, include_inactive=true, filters=tag=ops,importance>=0.8,source in [ci,manual], metadata=env=prod,owner=platform; latency=85ms]",
  );

  // Record-shaped filters and sub-millisecond / zero latency_ms
  const recordFilters = await render({
    results: [sampleHit],
    explanation: {
      latency_ms: 0.4,
      scope: {
        profile: "personal",
        include_inactive: false,
        filters: { topic: "infra", empty: "" },
      },
    },
  }, "text");
  assert.equal(
    recordFilters.split("\n").at(-1),
    "[explain: profile=personal, filters=topic=infra; latency=0.4ms]",
  );

  const zeroLatency = await render({
    results: [sampleHit],
    explanation: { latency_ms: 0 },
  }, "text");
  assert.equal(zeroLatency.split("\n").at(-1), "[explain: latency=0ms]");

  // Empty/invalid scope fields and negative/non-finite latency_ms suppress footer completely
  for (const explanation of [
    { scope: {} },
    {
      latency_ms: -5,
      scope: {
        profile: "   ",
        categories: ["", null, "  "],
        project: null,
        include_inactive: false,
        filters: [],
        metadata: {},
        min_score: 0,
      },
    },
    {
      latency_ms: Number.NaN,
      scope: {
        filters: [{ key: "tag", op: "=", value: "" }, null],
        metadata: { a: null, b: undefined },
      },
    },
    { latency_ms: Number.POSITIVE_INFINITY },
  ]) {
    const omitted = await render({ results: [sampleHit], explanation }, "text");
    assert.doesNotMatch(omitted, /\[explain:/);
  }
});

test("render stage-2 compaction strips rich explanation.scope metadata from text footer under tight budget", async () => {
  const makeEnvelope = () => ({
    results: [
      { category: "agent", id: 1, summary: "Keep database migrations scripted and reversible." },
      { category: "code", id: 2, summary: "Verify rollback paths in staging before deploying." },
    ],
    explanation: {
      reranker_applied: true,
      latency_ms: 24,
      scope: {
        profile: "coding",
        categories: ["agent", "code"],
        project: "memory-hub",
        include_inactive: true,
        min_score: 0.6,
        filters: [{ key: "tag", op: "=", value: "ops" }],
        metadata: { env: "prod" },
      },
      dropped: { inactive: 1 },
    },
  });

  const fullFooterText = [
    "[explain: reranker_applied; dropped: inactive=1, token_budget=2; min_score=0.6, profile=coding, categories=agent,code, project=memory-hub, include_inactive=true, filters=tag=ops, metadata=env=prod; latency=24ms]",
    "[truncated: omitted=2]",
  ].join("\n");
  const compactedFooterText = [
    "[explain: reranker_applied, compacted; dropped: inactive=1, token_budget=2; latency=24ms]",
    "[truncated: omitted=2]",
  ].join("\n");
  const fullTokens = countTokens(fullFooterText + "\n", { disallowedSpecial: new Set() });
  const compactedTokens = countTokens(compactedFooterText + "\n", { disallowedSpecial: new Set() });
  assert.ok(compactedTokens < fullTokens);

  const exactCompacted = await render(makeEnvelope(), "text", compactedTokens);
  assert.ok(countTokens(exactCompacted + "\n", { disallowedSpecial: new Set() }) <= compactedTokens);
  assert.equal(exactCompacted, compactedFooterText);

  const compactedWithRoom = await render(makeEnvelope(), "text", fullTokens - 1);
  assert.ok(countTokens(compactedWithRoom + "\n", { disallowedSpecial: new Set() }) <= fullTokens - 1);
  assert.match(compactedWithRoom, /\[explain: reranker_applied, compacted; dropped: inactive=1.*; latency=24ms\]/);
  assert.doesNotMatch(compactedWithRoom, /profile=|categories=|filters=|metadata=|min_score=/);
});

test("textOutput renders non-active lifecycle_status badges on compact and full recall rows while omitting [active]", async () => {
  const compactEnvelope = {
    results: [
      { category: "agent", id: "1", recorded_at: "2026-11-01", summary: "Active compact fact" },
      { category: "agent", id: "2", recorded_at: "2026-10-01", lifecycle_status: "active", summary: "Explicit active fact" },
      { category: "agent", id: "3", recorded_at: "2026-09-01", lifecycle_status: "superseded", summary: "Old decision" },
      { category: "agent", id: "4", recorded_at: "2026-08-01", lifecycle_status: "archived", summary: "Archived decision" },
      { category: "agent", id: "5", recorded_at: "2026-07-01", lifecycle_status: "forgotten", summary: "Forgotten note" },
      { category: "agent", id: "6", recorded_at: "2026-06-01", lifecycle_status: "expired", summary: "Expired ephemeral note" },
    ],
  };

  const compactText = await render(compactEnvelope, "text");
  assert.deepEqual(compactText.split("\n"), [
    "[agent/1] 2026-11-01 Active compact fact",
    "[agent/2] 2026-10-01 Explicit active fact",
    "[agent/3] 2026-09-01 [superseded] Old decision",
    "[agent/4] 2026-08-01 [archived] Archived decision",
    "[agent/5] 2026-07-01 [forgotten] Forgotten note",
    "[agent/6] 2026-06-01 [expired] Expired ephemeral note",
  ]);

  const fullEnvelope = {
    results: [
      {
        category: "agent",
        id: "10",
        lifecycle_status: "active",
        document: "Active full recall document",
        metadata: { recorded_at: "2026-11-02", lifecycle_status: "active" },
      },
      {
        category: "agent",
        id: "11",
        lifecycle_status: "superseded",
        document: "Superseded full recall document",
        metadata: { recorded_at: "2026-10-02", lifecycle_status: "active" },
      },
      {
        category: "agent",
        id: "12",
        document: "Metadata-only archived full document",
        metadata: { recorded_at: "2026-09-02", lifecycle_status: "archived" },
      },
      {
        category: "agent",
        id: "13",
        document: "Metadata-only active full document",
        metadata: { recorded_at: "2026-08-02", lifecycle_status: "active" },
      },
    ],
  };

  const fullText = await render(fullEnvelope, "text");
  assert.deepEqual(fullText.split("\n"), [
    "[agent/10] 2026-11-02 Active full recall document",
    "[agent/11] 2026-10-02 [superseded] Superseded full recall document",
    "[agent/12] 2026-09-02 [archived] Metadata-only archived full document",
    "[agent/13] 2026-08-02 Metadata-only active full document",
  ]);
});

test("render truncates list (memories) envelopes with boundary item clipping across formats", async () => {
  const opts = { disallowedSpecial: new Set() };
  const makeListEnvelope = () => ({
    memories: [
      { id: "m1", document: "First concise memory record.", lifecycle_status: "active" },
      { id: "m2", document: "Second longer 🌎 中文 memory document that should be clipped to fit budget. ".repeat(4), lifecycle_status: "active" },
      { id: "m3", document: "Third memory record that will be omitted.", lifecycle_status: "active" },
    ],
    category: "agent",
    limit: 20,
    offset: 0,
    include_inactive: false,
  });

  for (const format of ["compact", "json", "text"]) {
    const input = makeListEnvelope();
    const snapshot = structuredClone(input);
    const oneItemTokens = countTokens(
      (await render({ ...input, memories: input.memories.slice(0, 1), truncated: true, omitted_count: 2 }, format)) + "\n",
      opts,
    );
    const twoItemTokens = countTokens(
      (await render({ ...input, memories: input.memories.slice(0, 2), truncated: true, omitted_count: 1 }, format)) + "\n",
      opts,
    );
    const budget = Math.floor((oneItemTokens + twoItemTokens) / 2);

    const output = await render(input, format, budget);
    assert.ok(countTokens(output + "\n", opts) <= budget, `${format} exceeded budget`);
    assert.deepEqual(input, snapshot, `${format} must not mutate caller input`);

    if (format === "text") {
      assert.match(output, /\[agent\/m1\] First concise memory record\./);
      assert.match(output, /\[agent\/m2\] Second longer .*… \[clipped\]/);
      assert.match(output, /\[truncated: omitted=1\]/);
    } else {
      const parsed = JSON.parse(output);
      assert.equal(parsed.truncated, true);
      assert.equal(parsed.category, "agent");
      assert.equal(parsed.memories.length, 2);
      assert.equal(parsed.omitted_count, 1);
      assert.equal(parsed.memories[0].clipped, undefined);
      assert.equal(parsed.memories[1].clipped, true);
      assert.ok(parsed.memories[1].document.endsWith("…"));
    }
  }

  await assert.rejects(
    render(makeListEnvelope(), "compact", 5),
    /increase --max-tokens to fit result metadata/,
  );
});

test("render truncates history (items) envelopes, preserves count consistency, and clips boundary items", async () => {
  const opts = { disallowedSpecial: new Set() };
  const makeHistoryEnvelope = () => ({
    items: [
      { category: "agent", id: "v1", lifecycle_status: "archived", recorded_at: "2026-10-01", summary: "Initial policy revision." },
      { category: "agent", id: "v2", lifecycle_status: "superseded", recorded_at: "2026-11-01", summary: "Detailed intermediate revision 🌎 中文 explaining rollout constraints. ".repeat(4) },
      { category: "agent", id: "v3", lifecycle_status: "active", recorded_at: "2026-12-01", summary: "Current active policy head." },
    ],
    requested: { category: "agent", id: "v1" },
    requested_index: 0,
    head: { category: "agent", id: "v3", lifecycle_status: "active" },
    count: 3,
    max_hops: 20,
    truncated: false,
    broken_link: false,
  });

  for (const format of ["compact", "json", "text"]) {
    const input = makeHistoryEnvelope();
    const snapshot = structuredClone(input);
    const oneItemTokens = countTokens(
      (await render({ ...input, items: input.items.slice(0, 1), count: 1, truncated: true, omitted_count: 2 }, format)) + "\n",
      opts,
    );
    const twoItemTokens = countTokens(
      (await render({ ...input, items: input.items.slice(0, 2), count: 2, truncated: true, omitted_count: 1 }, format)) + "\n",
      opts,
    );
    const budget = twoItemTokens - 8;

    const output = await render(input, format, budget);
    assert.ok(countTokens(output + "\n", opts) <= budget, `${format} exceeded budget`);
    assert.deepEqual(input, snapshot, `${format} must not mutate caller input`);

    if (format === "text") {
      assert.match(output, /\[agent\/v1\]/);
      assert.match(output, /\[clipped\]/);
      assert.match(output, /\[truncated: omitted=1\]/);
    } else {
      const parsed = JSON.parse(output);
      assert.equal(parsed.truncated, true);
      assert.equal(parsed.items.length, 2);
      assert.equal(parsed.count, 2);
      assert.equal(parsed.omitted_count, 1);
      assert.equal(parsed.items[0].clipped, undefined);
      assert.equal(parsed.items[1].clipped, true);
      assert.ok(parsed.items[1].summary.endsWith("…"));
    }
  }

  await assert.rejects(
    render(makeHistoryEnvelope(), "compact", 5),
    /increase --max-tokens to fit result metadata/,
  );
});

test("render truncates thread (messages) envelopes and clips content boundary items across formats", async () => {
  const opts = { disallowedSpecial: new Set() };
  const makeThreadEnvelope = () => ({
    messages: [
      { id: "msg-1", subject: "Re: Deploy", content: "Looks good to ship." },
      { id: "msg-2", subject: "Re: Deploy", content: "Follow-up notes with 🌎 中文 details about staging verification. ".repeat(4) },
      { id: "msg-3", subject: "Re: Deploy", content: "Final confirmation after release." },
    ],
    total: 12,
    offset: 0,
    limit: 10,
  });

  for (const format of ["compact", "json", "text"]) {
    const input = makeThreadEnvelope();
    const snapshot = structuredClone(input);
    const oneItemTokens = countTokens(
      (await render({ ...input, messages: input.messages.slice(0, 1), truncated: true, omitted_count: 2 }, format)) + "\n",
      opts,
    );
    const twoItemTokens = countTokens(
      (await render({ ...input, messages: input.messages.slice(0, 2), truncated: true, omitted_count: 1 }, format)) + "\n",
      opts,
    );
    const budget = Math.floor((oneItemTokens + twoItemTokens) / 2);

    const output = await render(input, format, budget);
    assert.ok(countTokens(output + "\n", opts) <= budget, `${format} exceeded budget`);
    assert.deepEqual(input, snapshot, `${format} must not mutate caller input`);

    if (format === "text") {
      assert.match(output, /\[msg-1\] Re: Deploy: Looks good to ship\./);
      assert.match(output, /\[msg-2\] Re: Deploy: Follow-up notes .*… \[clipped\]/);
      assert.match(output, /\[truncated: omitted=1\]/);
    } else {
      const parsed = JSON.parse(output);
      assert.equal(parsed.truncated, true);
      assert.equal(parsed.total, 12);
      assert.equal(parsed.messages.length, 2);
      assert.equal(parsed.omitted_count, 1);
      assert.equal(parsed.messages[0].clipped, undefined);
      assert.equal(parsed.messages[1].clipped, true);
      assert.ok(parsed.messages[1].content.endsWith("…"));
    }
  }

  await assert.rejects(
    render(makeThreadEnvelope(), "compact", 5),
    /increase --max-tokens to fit result metadata/,
  );
});

test("render truncates related (related_to and referenced_by) envelopes across formats", async () => {
  const opts = { disallowedSpecial: new Set() };
  const makeRelatedEnvelope = () => ({
    requested: { category: "agent", id: "42" },
    related_to: [
      { category: "code", id: "7", document: "Rotation helper", lifecycle_status: "active" },
      { category: "code", id: "8", document: "Auth middleware with 🌎 中文 notes and detailed description. ".repeat(3), lifecycle_status: "active" },
    ],
    referenced_by: [
      { category: "agent", id: "55", document: "Follow-up ADR referencing the token policy. ".repeat(3), lifecycle_status: "active" },
      { category: "agent", id: "56", document: "Postmortem checklist.", lifecycle_status: "active" },
    ],
    truncated: false,
  });

  for (const format of ["compact", "json", "text"]) {
    const input = makeRelatedEnvelope();
    const snapshot = structuredClone(input);
    const full = await render(input, format);
    const fullTokens = countTokens(full + "\n", opts);
    const budget = Math.floor(fullTokens * 0.6);

    const output = await render(input, format, budget);
    assert.ok(countTokens(output + "\n", opts) <= budget, `${format} exceeded budget`);
    assert.deepEqual(input, snapshot, `${format} must not mutate caller input`);

    if (format === "text") {
      assert.match(output, /Related to:/);
      assert.match(output, /\[truncated: omitted=\d+\]/);
    } else {
      const parsed = JSON.parse(output);
      assert.equal(parsed.truncated, true);
      const kept = parsed.related_to.length + parsed.referenced_by.length;
      assert.equal(parsed.omitted_count, 4 - kept);
      assert.ok(kept >= 1 && kept < 4);
    }
  }

  await assert.rejects(
    render(makeRelatedEnvelope(), "compact", 5),
    /increase --max-tokens to fit result metadata/,
  );
});

test("render truncates read (text) envelopes with Unicode-safe slicing and next_offset adjustment", async () => {
  const opts = { disallowedSpecial: new Set() };
  const body = "🌎 中文 alpha beta gamma delta ".repeat(20);
  const makeReadEnvelope = (offset = 100) => ({
    category: "documents",
    id: "doc-9",
    lifecycle_status: "active",
    offset,
    total: 5000,
    text: body,
    next_offset: null,
    related_to: [{ category: "agent", id: "1" }],
  });

  for (const format of ["compact", "json", "text"]) {
    const input = makeReadEnvelope(100);
    const snapshot = structuredClone(input);
    const full = await render(input, format);
    const fullTokens = countTokens(full + "\n", opts);
    const budget = Math.floor(fullTokens * 0.5);

    const output = await render(input, format, budget);
    assert.ok(countTokens(output + "\n", opts) <= budget, `${format} exceeded budget`);
    assert.deepEqual(input, snapshot, `${format} must not mutate caller input`);

    if (format === "text") {
      assert.match(output, /truncated: true/);
      assert.match(output, /clipped: true/);
      assert.match(output, /next_offset: \d+/);
    } else {
      const parsed = JSON.parse(output);
      assert.equal(parsed.truncated, true);
      assert.equal(parsed.clipped, true);
      assert.ok(parsed.text.endsWith("…"));
      const keptCodePoints = [...parsed.text].length - 1;
      assert.ok(keptCodePoints >= 1 && keptCodePoints < [...body].length);
      assert.equal(parsed.text, [...body].slice(0, keptCodePoints).join("") + "…");
      assert.equal(parsed.next_offset, 100 + keptCodePoints);
    }
  }

  // Non-numeric offset leaves next_offset untouched.
  const noOffset = { category: "documents", id: "doc-9", text: body };
  const noOffsetOut = JSON.parse(await render(noOffset, "compact", 45));
  assert.equal(noOffsetOut.truncated, true);
  assert.equal(noOffsetOut.clipped, true);
  assert.equal("next_offset" in noOffsetOut, false);

  await assert.rejects(
    render(makeReadEnvelope(0), "compact", 5),
    /increase --max-tokens to fit result metadata/,
  );
});

test("render truncates get (document) envelopes with Unicode-safe slicing across formats", async () => {
  const opts = { disallowedSpecial: new Set() };
  const doc = "🌎 中文 deployment runbook step details ".repeat(20);
  const makeGetEnvelope = () => ({
    category: "agent",
    id: "mem-77",
    lifecycle_status: "active",
    document: doc,
    metadata: { project: "memory-hub" },
  });

  for (const format of ["compact", "json", "text"]) {
    const input = makeGetEnvelope();
    const snapshot = structuredClone(input);
    const full = await render(input, format);
    const fullTokens = countTokens(full + "\n", opts);
    const budget = Math.floor(fullTokens * 0.5);

    const output = await render(input, format, budget);
    assert.ok(countTokens(output + "\n", opts) <= budget, `${format} exceeded budget`);
    assert.deepEqual(input, snapshot, `${format} must not mutate caller input`);

    if (format === "text") {
      assert.match(output, /truncated: true/);
      assert.match(output, /clipped: true/);
      assert.match(output, /…/);
    } else {
      const parsed = JSON.parse(output);
      assert.equal(parsed.truncated, true);
      assert.equal(parsed.clipped, true);
      assert.equal(parsed.id, "mem-77");
      assert.ok(parsed.document.endsWith("…"));
      const keptCodePoints = [...parsed.document].length - 1;
      assert.ok(keptCodePoints >= 1 && keptCodePoints < [...doc].length);
      assert.equal(parsed.document, [...doc].slice(0, keptCodePoints).join("") + "…");
    }
  }

  await assert.rejects(
    render(makeGetEnvelope(), "compact", 5),
    /increase --max-tokens to fit result metadata/,
  );
});



test("render never returns an empty read or get slice as success", async () => {
  const opts = { disallowedSpecial: new Set() };
  for (const envelope of [
    { id: "1", offset: 10, text: "alpha beta ".repeat(50), next_offset: null },
    { id: "1", document: "alpha beta ".repeat(50) },
  ]) {
    const field = "text" in envelope ? "text" : "document";
    const empty = { ...envelope, [field]: "", truncated: true, clipped: true };
    if (field === "text") empty.next_offset = envelope.offset;
    // Room for the metadata and an empty string, but not for one character.
    const budget = countTokens(JSON.stringify(empty) + "\n", opts);
    await assert.rejects(render(envelope, "compact", budget), /increase --max-tokens/);
  }
});

test("textOutput formats unbounded list (memories) envelopes with category fallback, lifecycle status, and edge cases", async () => {
  const envelope = {
    memories: [
      {
        category: "agent",
        id: "101",
        document: "Active memory with top-level category",
        lifecycle_status: "active",
        metadata: { recorded_at: "2026-11-01", provenance: "notes/a.md" },
      },
      {
        id: "102",
        document: "Archived memory inheriting envelope category",
        lifecycle_status: "archived",
        metadata: { recorded_at: "2026-10-15" },
      },
      {
        id: "103",
        document: "Superseded via metadata without row category",
        metadata: { lifecycle_status: "superseded" },
      },
      {
        id: "104",
        document: "Plain record without metadata",
      },
    ],
    category: "agent",
    limit: 20,
    offset: 0,
    include_inactive: true,
  };

  const text = await render(envelope, "text");
  assert.deepEqual(text.split("\n"), [
    "[agent/101] 2026-11-01 Active memory with top-level category notes/a.md",
    "[agent/102] 2026-10-15 [archived] Archived memory inheriting envelope category",
    "[agent/103] [superseded] Superseded via metadata without row category",
    "[agent/104] Plain record without metadata",
  ]);

  const noCategoryText = await render({ memories: [{ id: "201", document: "Categoryless row" }] }, "text");
  assert.equal(noCategoryText, "[201] Categoryless row");

  const emptyText = await render({ memories: [], category: "agent", limit: 10, offset: 0 }, "text");
  assert.equal(emptyText, "No memories");

  const fallbackText = await render({ memories: ["not-a-record"], category: "agent" }, "text");
  assert.equal(fallbackText, 'memories: ["not-a-record"]\ncategory: agent');
});

test("textOutput formats unbounded thread (messages) envelopes with metadata, partial header, and edge cases", async () => {
  const envelope = {
    messages: [
      {
        id: "901",
        metadata: {
          date: "2026-04-01",
          sender: "alice@example.com",
          subject: "Q2 Release",
        },
        document: "Initial release plan\nwith wrapped lines.",
      },
      {
        id: "902",
        date: "2026-04-02",
        from: "bob@example.com",
        subject: "Re: Q2 Release",
        content: "Approved after staging checks.",
      },
      {
        id: "903",
        document: "Message without metadata.",
      },
    ],
    total: 5,
    partial: true,
  };

  const text = await render(envelope, "text");
  assert.deepEqual(text.split("\n"), [
    "[partial results]",
    "[901] 2026-04-01 alice@example.com Q2 Release: Initial release plan with wrapped lines.",
    "[902] 2026-04-02 bob@example.com Re: Q2 Release: Approved after staging checks.",
    "[903] Message without metadata.",
  ]);

  const emptyText = await render({ messages: [], total: 0, partial: false }, "text");
  assert.equal(emptyText, "No messages");

  const emptyPartialText = await render({ messages: [], total: 0, partial: true }, "text");
  assert.equal(emptyPartialText, "[partial results]");

  const fallbackText = await render({ messages: ["raw-entry"], total: 1 }, "text");
  assert.equal(fallbackText, 'messages: ["raw-entry"]\ntotal: 1');
});

test("render marks clipped related items with [clipped] in text format under --max-tokens", async () => {
  const opts = { disallowedSpecial: new Set() };
  const input = {
    requested: { category: "agent", id: "42" },
    related_to: [
      { category: "code", id: "7", document: "Rotation helper", lifecycle_status: "active" },
      {
        category: "code",
        id: "8",
        document: "Auth middleware with 🌎 中文 notes and detailed description. ".repeat(4),
        lifecycle_status: "active",
      },
      { category: "code", id: "9", document: "Omitted related item.", lifecycle_status: "active" },
    ],
    referenced_by: [],
    truncated: false,
  };

  const oneItemTokens = countTokens(
    (await render({ ...input, related_to: input.related_to.slice(0, 1), truncated: true, omitted_count: 2 }, "text")) + "\n",
    opts,
  );
  const twoItemTokens = countTokens(
    (await render({ ...input, related_to: input.related_to.slice(0, 2), truncated: true, omitted_count: 1 }, "text")) + "\n",
    opts,
  );
  const budget = Math.floor((oneItemTokens + twoItemTokens) / 2);

  const output = await render(input, "text", budget);
  assert.ok(countTokens(output + "\n", opts) <= budget, "text exceeded budget");
  assert.match(output, /Related to:\n {2}\[code\/7\] \[active\] Rotation helper/);
  assert.match(output, / {2}\[code\/8\] \[active\] Auth middleware .*… \[clipped\]/);
  assert.match(output, /\[truncated: omitted=1\]/);
});

test("render clips single long document hit (>1024 chars) in results envelopes across formats", async () => {
  const opts = { disallowedSpecial: new Set() };
  const longDoc = "alpha beta gamma delta epsilon zeta ".repeat(45); // >1500 chars
  assert.ok(longDoc.length > 1024);
  const makeEnvelope = () => ({
    results: [
      {
        category: "documents",
        id: "doc-1",
        recorded_at: "2026-12-01",
        document: longDoc,
      },
    ],
    explanation: {
      reranker_applied: false,
      dropped: { inactive: 1 },
    },
  });

  for (const format of ["compact", "json", "text"]) {
    const input = makeEnvelope();
    const snapshot = structuredClone(input);
    const budget = 150;
    const output = await render(input, format, budget);
    assert.ok(countTokens(output + "\n", opts) <= budget, `${format} exceeded budget`);
    assert.deepEqual(input, snapshot, `${format} must not mutate caller input`);

    if (format === "text") {
      assert.match(output, /\[documents\/doc-1\]/);
      assert.match(output, /… \[clipped\]/);
      assert.match(output, /\[truncated\]$/);
      assert.doesNotMatch(output, /omitted=/);
    } else {
      const parsed = JSON.parse(output);
      assert.equal(parsed.truncated, true);
      assert.equal(parsed.results.length, 1);
      assert.equal(parsed.results[0].clipped, true);
      assert.ok(parsed.results[0].document.endsWith("…"));
      assert.ok(parsed.results[0].document.length > 1 && parsed.results[0].document.length < longDoc.length);
      assert.equal(parsed.omitted_count, 0);
      assert.equal(parsed.explanation.dropped.token_budget, 0);
    }
  }
});

test("render clips content hits and >1024-char summary hits in results envelopes with accurate eviction counts", async () => {
  const opts = { disallowedSpecial: new Set() };
  const longContent = "thread reply body detail ".repeat(60); // 1500 chars
  const longSummary = "concise summary sentence ".repeat(60); // 1500 chars
  assert.ok(longContent.length > 1024);
  assert.ok(longSummary.length > 1024);

  // Content hit in results envelope across all formats.
  const contentEnvelope = {
    results: [
      { category: "email", id: "msg-1", content: longContent },
      { category: "email", id: "msg-2", content: longContent },
    ],
    explanation: {
      dropped: { token_budget: 2 },
    },
  };
  for (const format of ["compact", "json", "text"]) {
    const output = await render(structuredClone(contentEnvelope), format, 150);
    assert.ok(countTokens(output + "\n", opts) <= 150, `content ${format} exceeded budget`);
    if (format === "text") {
      assert.match(output, /\[email\/msg-1\]/);
      assert.match(output, /… \[clipped\]/);
      assert.match(output, /\[truncated: omitted=1\]$/);
    } else {
      const parsed = JSON.parse(output);
      assert.equal(parsed.truncated, true);
      assert.equal(parsed.results.length, 1);
      assert.equal(parsed.results[0].id, "msg-1");
      assert.equal(parsed.results[0].clipped, true);
      assert.ok(parsed.results[0].content.endsWith("…"));
      assert.ok(parsed.results[0].content.length < longContent.length);
      assert.equal(parsed.omitted_count, 1);
      assert.equal(parsed.explanation.dropped.token_budget, 3); // base 2 + omitted 1
    }
  }

  // Summary hit exceeding 1024 characters is clipped instead of dropped.
  const summaryEnvelope = {
    results: [
      { category: "agent", id: "sum-1", summary: longSummary },
      { category: "agent", id: "sum-2", summary: longSummary },
    ],
    explanation: { dropped: {} },
  };
  const boundedSummary = JSON.parse(await render(summaryEnvelope, "compact", 150));
  assert.equal(boundedSummary.truncated, true);
  assert.equal(boundedSummary.results.length, 1);
  assert.equal(boundedSummary.results[0].clipped, true);
  assert.ok(boundedSummary.results[0].summary.endsWith("…"));
  assert.ok(boundedSummary.results[0].summary.length < longSummary.length);
  assert.equal(boundedSummary.omitted_count, 1);
  assert.equal(boundedSummary.explanation.dropped.token_budget, 1);

  // When a hit has both summary and document, LIST_CLIP_FIELDS clips summary first.
  const dualFieldEnvelope = {
    results: [
      {
        category: "agent",
        id: "dual-1",
        summary: longSummary,
        document: "short doc",
      },
    ],
  };
  const boundedDual = JSON.parse(await render(dualFieldEnvelope, "compact", 120));
  assert.equal(boundedDual.results.length, 1);
  assert.equal(boundedDual.results[0].clipped, true);
  assert.ok(boundedDual.results[0].summary.endsWith("…"));
  assert.equal(boundedDual.results[0].document, "short doc");
  assert.equal(boundedDual.omitted_count, 0);

  // When even 1 char + "…" exceeds remaining budget, boundary hit is omitted cleanly.
  const tinyBase = {
    results: [],
    truncated: true,
    omitted_count: 1,
    explanation: { dropped: { token_budget: 1 } },
  };
  const tinyBudget = countTokens(JSON.stringify(tinyBase) + "\n", opts);
  const omittedAll = JSON.parse(await render(
    {
      results: [{ category: "documents", id: "doc-tiny", document: longContent }],
      explanation: { dropped: {} },
    },
    "compact",
    tinyBudget,
  ));
  assert.equal(omittedAll.truncated, true);
  assert.deepEqual(omittedAll.results, []);
  assert.equal(omittedAll.omitted_count, 1);
  assert.equal(omittedAll.explanation.dropped.token_budget, 1);
});

test("textOutput formats forget responses with derived synthesis warnings, archive results, and lookup unavailability", async () => {
  const warnText = await render(
    {
      category: "agent",
      id: "42",
      status: "forgotten",
      success: true,
      derived_syntheses: [
        { category: "agent", id: "99", document: "Theme summary A", lifecycle_status: "active" },
        { category: "agent", id: "100", document: "Theme summary B", lifecycle_status: "active" },
      ],
      derived_syntheses_truncated: true,
    },
    "text",
  );
  assert.match(warnText, /^Forgotten \[agent\/42\]/);
  assert.match(warnText, /Warning: 2 active derived syntheses still reference this note:/);
  assert.match(warnText, /\[agent\/99\].*Theme summary A/);
  assert.match(warnText, /\[agent\/100\].*Theme summary B/);
  assert.match(warnText, /\[truncated: more derived syntheses may exist\]/);

  const partialArchiveText = await render(
    {
      category: "agent",
      id: "42",
      status: "forgotten",
      success: true,
      derived_syntheses: [
        { category: "agent", id: "99", document: "Theme summary A", lifecycle_status: "active" },
        { category: "agent", id: "100", document: "Theme summary B", lifecycle_status: "active" },
      ],
      derived_syntheses_truncated: false,
      archived_derived_syntheses: [
        { category: "agent", id: "99", document: "Theme summary A", lifecycle_status: "archived" },
      ],
      failed_derived_syntheses: [
        { category: "agent", id: "100", error: "Memory backend unavailable" },
      ],
    },
    "text",
  );
  assert.match(partialArchiveText, /Archived 1 derived synthesis:/);
  assert.match(partialArchiveText, /Warning: failed to archive 1 derived synthesis:/);
  assert.match(partialArchiveText, /\[agent\/100\] Memory backend unavailable/);

  const unavailableText = await render(
    {
      category: "agent",
      id: "42",
      status: "forgotten",
      success: true,
      derived_syntheses: [],
      derived_syntheses_truncated: false,
      derived_syntheses_lookup_unavailable: true,
    },
    "text",
  );
  assert.match(unavailableText, /^Forgotten \[agent\/42\]/);
  assert.match(unavailableText, /Warning: derived synthesis lookup was unavailable/);

  const cleanText = await render(
    {
      category: "agent",
      id: "42",
      status: "forgotten",
      success: true,
      derived_syntheses: [],
      derived_syntheses_truncated: false,
    },
    "text",
  );
  assert.equal(cleanText, "Forgotten [agent/42]");
});

test("textOutput formats store dry-run preview and --check-similar responses with similar_memories", async () => {
  const dryRunPayload = {
    stored: false,
    category: "agent",
    similar_check_status: "ok",
    similar_memories: [
      {
        category: "agent",
        id: "a-1",
        summary: "Switch deployments to rolling updates.",
        recorded_at: "2026-03-01",
        provenance: "codex",
        score: 0.9124,
      },
      {
        category: "agent",
        id: "a-2",
        summary: "Canary rollout checklist.",
        score: Number.NaN,
      },
    ],
  };

  const dryRunText = await render(dryRunPayload, "text");
  assert.deepEqual(dryRunText.split("\n"), [
    "Dry run (not stored) [agent]",
    "Similar memories (2):",
    "  [agent/a-1] 2026-03-01 Switch deployments to rolling updates. codex (score=0.912)",
    "  [agent/a-2] Canary rollout checklist.",
  ]);
  // JSON and compact output modes remain unchanged.
  assert.equal(await render(dryRunPayload, "json"), JSON.stringify(dryRunPayload, null, 2));
  assert.equal(await render(dryRunPayload, "compact"), JSON.stringify(dryRunPayload));

  const storedPayload = {
    category: "agent",
    id: "new-1",
    document: "Switch deployments\n  to rolling updates.",
    similar_check_status: "ok",
    similar_memories: [
      {
        category: "agent",
        id: "a-1",
        summary: "Existing rolling deploy note.",
        score: 0.85,
      },
    ],
  };
  const storedText = await render(storedPayload, "text");
  assert.deepEqual(storedText.split("\n"), [
    "Stored [agent/new-1] Switch deployments to rolling updates.",
    "Similar memories (1):",
    "  [agent/a-1] Existing rolling deploy note. (score=0.85)",
  ]);

  const emptyDryRun = await render(
    {
      stored: false,
      category: "code",
      similar_check_status: "ok",
      similar_memories: [],
    },
    "text",
  );
  assert.deepEqual(emptyDryRun.split("\n"), [
    "Dry run (not stored) [code]",
    "No similar memories found.",
  ]);

  const emptyStored = await render(
    {
      category: "agent",
      id: 77,
      summary: "Fresh decision note.",
      similar_check_status: "ok",
      similar_memories: [],
    },
    "text",
  );
  assert.deepEqual(emptyStored.split("\n"), [
    "Stored [agent/77] Fresh decision note.",
    "No similar memories found.",
  ]);

  const unavailableDryRun = await render(
    {
      stored: false,
      category: "agent",
      similar_check_status: "unavailable",
      similar_memories: [],
    },
    "text",
  );
  assert.deepEqual(unavailableDryRun.split("\n"), [
    "Dry run (not stored) [agent]",
    "Warning: similar memory lookup was unavailable.",
  ]);

  const unavailableStored = await render(
    {
      category: "agent",
      id: "new-2",
      summary: "Stored despite lookup failure.",
      similar_check_status: "unavailable",
      similar_memories: [],
    },
    "text",
  );
  assert.deepEqual(unavailableStored.split("\n"), [
    "Stored [agent/new-2] Stored despite lookup failure.",
    "Warning: similar memory lookup was unavailable.",
  ]);

  // Edge cases: missing category/id and non-record items in similar_memories do not throw.
  const edgePayload = {
    similar_memories: [
      null,
      "raw-entry",
      { summary: "missing category and id", score: 0.7 },
      { category: "agent", id: 0, summary: "Zero ID hit.", score: 0 },
    ],
  };
  const edgeText = await render(edgePayload, "text");
  assert.deepEqual(edgeText.split("\n"), [
    "Memory stored",
    "Similar memories (4):",
    "  null",
    "  raw-entry",
    '  {"summary":"missing category and id","score":0.7}',
    "  [agent/0] Zero ID hit. (score=0)",
  ]);

  const dryRunNoCategory = await render(
    { stored: false, similar_memories: [] },
    "text",
  );
  assert.deepEqual(dryRunNoCategory.split("\n"), [
    "Dry run (not stored)",
    "No similar memories found.",
  ]);
});
