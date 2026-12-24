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
  await assert.rejects(render({ document: "long".repeat(100) }, "json", 8), /exceeds/);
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
    "[explain: reranker_applied, lexical_timed_out; dropped: inactive=2, below_min_score=1]",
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


