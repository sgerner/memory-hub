// Keep ranked hits intact whenever possible, including their lookup keys.
function isRecord(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

export function contextBundle(response) {
  const envelope = Array.isArray(response) ? { results: response } : response;
  const seen = new Set();
  let deduped = 0;
  const results = envelope.results.filter(({ category, id }) => {
    const key = JSON.stringify([category, String(id)]);
    if (seen.has(key)) {
      deduped += 1;
      return false;
    }
    seen.add(key);
    return true;
  });
  if (!isRecord(envelope.explanation)) {
    return { ...envelope, results };
  }
  const prevDropped = isRecord(envelope.explanation.dropped) ? envelope.explanation.dropped : {};
  const prevDedup = typeof prevDropped.context_dedup === "number" ? prevDropped.context_dedup : 0;
  return {
    ...envelope,
    results,
    explanation: {
      ...envelope.explanation,
      dropped: {
        ...prevDropped,
        context_dedup: prevDedup + deduped,
      },
    },
  };
}

function formatScore(value) {
  return String(Number(value.toFixed(3)));
}

function primaryScore(explanation) {
  const keys = typeof explanation.ranked_by === "string" && explanation.ranked_by.startsWith("cross_encoder")
    ? ["rerank_score", "cross_encoder_score", "hybrid_score", "vector_score", "text_score"]
    : ["hybrid_score", "rerank_score", "cross_encoder_score", "vector_score", "text_score"];
  for (const key of keys) {
    if (typeof explanation[key] === "number" && Number.isFinite(explanation[key])) {
      return explanation[key];
    }
  }
  return null;
}

function formatHitExplanation(explanation) {
  if (!isRecord(explanation)) return "";
  const parts = [];
  if (typeof explanation.matched_via === "string" && explanation.matched_via) {
    parts.push(`via=${explanation.matched_via}`);
  }
  if (typeof explanation.ranked_by === "string" && explanation.ranked_by) {
    parts.push(`rank=${explanation.ranked_by}`);
  }
  const score = primaryScore(explanation);
  if (score !== null) {
    parts.push(`score=${formatScore(score)}`);
  }
  if (explanation.exact_name_pinned === true) {
    parts.push("pinned=exact_name");
  }
  const hasGrounded = typeof explanation.grounded === "boolean";
  const hasCoverage =
    typeof explanation.grounding_coverage === "number" &&
    Number.isFinite(explanation.grounding_coverage);
  if (hasGrounded || hasCoverage) {
    const pct = hasCoverage
      ? `${Math.round(Math.max(0, Math.min(1, explanation.grounding_coverage)) * 100)}%`
      : null;
    if (hasGrounded && pct !== null) {
      parts.push(`grounded=${explanation.grounded}(${pct})`);
    } else if (hasGrounded) {
      parts.push(`grounded=${explanation.grounded}`);
    } else {
      parts.push(`grounding=${pct}`);
    }
  }
  return parts.length ? `(${parts.join(" ")})` : "";
}

function cleanCategories(list) {
  if (!Array.isArray(list)) return [];
  const seen = new Set();
  const cleaned = [];
  for (const raw of list) {
    if (typeof raw !== "string") continue;
    const trimmed = raw.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    cleaned.push(trimmed);
  }
  return cleaned;
}

function formatPartialLine(value) {
  if (!isRecord(value)) return "";
  const failed = cleanCategories(value.failed_categories);
  const timedOut = cleanCategories(value.timed_out_categories);
  const embeddingFallback = Boolean(value.embedding_fallback);
  const degraded = Boolean(value.degraded);
  const partial = Boolean(value.partial);

  if (!partial && !degraded && !embeddingFallback && !failed.length && !timedOut.length) {
    return "";
  }

  const parts = [];
  if (embeddingFallback) parts.push("lexical fallback (embeddings unavailable)");
  if (failed.length) parts.push(`failed: ${failed.join(", ")}`);
  if (timedOut.length) parts.push(`timed_out: ${timedOut.join(", ")}`);

  const label = partial || failed.length || timedOut.length ? "partial results" : "degraded results";
  if (parts.length) {
    return `[${label}: ${parts.join("; ")}]`;
  }
  if (degraded && partial) {
    return "[partial results: degraded]";
  }
  return `[${label}]`;
}

function isPositiveFinite(value) {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

function formatScopeValue(value) {
  if (typeof value === "string") return value.trim();
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : "";
  if (typeof value === "boolean") return String(value);
  if (Array.isArray(value)) {
    const items = value.map(formatScopeValue).filter(Boolean);
    return items.length ? `[${items.join(",")}]` : "";
  }
  if (isRecord(value)) {
    return Object.keys(value).length ? JSON.stringify(value) : "";
  }
  return "";
}

function formatScopeFilters(filters) {
  if (Array.isArray(filters)) {
    const entries = [];
    for (const item of filters) {
      if (!isRecord(item)) continue;
      const key = cleanText(item.key);
      const op = cleanText(item.op);
      const val = formatScopeValue(item.value);
      if (!key || !op || val === "") continue;
      entries.push(/^[a-zA-Z]/.test(op) ? `${key} ${op} ${val}` : `${key}${op}${val}`);
    }
    return entries.length ? `filters=${entries.join(",")}` : "";
  }
  if (isRecord(filters)) {
    const entries = [];
    for (const [rawKey, rawVal] of Object.entries(filters)) {
      const key = cleanText(rawKey);
      const val = formatScopeValue(rawVal);
      if (!key || val === "") continue;
      entries.push(`${key}=${val}`);
    }
    return entries.length ? `filters=${entries.join(",")}` : "";
  }
  return "";
}

function formatScopeMetadata(metadata) {
  if (!isRecord(metadata)) return "";
  const entries = [];
  for (const [rawKey, rawVal] of Object.entries(metadata)) {
    const key = cleanText(rawKey);
    const val = formatScopeValue(rawVal);
    if (!key || val === "") continue;
    entries.push(`${key}=${val}`);
  }
  return entries.length ? `metadata=${entries.join(",")}` : "";
}

function formatScope(scope) {
  if (!isRecord(scope)) return "";
  const parts = [];
  const minScore = isPositiveFinite(scope.min_score) ? formatScore(scope.min_score) : null;
  const effectiveMinScore = isPositiveFinite(scope.effective_min_score)
    ? formatScore(scope.effective_min_score)
    : null;
  if (minScore !== null) {
    if (effectiveMinScore !== null && effectiveMinScore !== minScore) {
      parts.push(`min_score=${minScore} (effective=${effectiveMinScore})`);
    } else {
      parts.push(`min_score=${minScore}`);
    }
  } else if (effectiveMinScore !== null) {
    parts.push(`effective_min_score=${effectiveMinScore}`);
  }

  const profile = cleanText(scope.profile);
  if (profile) parts.push(`profile=${profile}`);

  const categories = cleanCategories(scope.categories);
  if (categories.length) parts.push(`categories=${categories.join(",")}`);

  const project = cleanText(scope.project);
  if (project) parts.push(`project=${project}`);

  if (scope.include_inactive === true) {
    parts.push("include_inactive=true");
  }

  const filters = formatScopeFilters(scope.filters);
  if (filters) parts.push(filters);

  const metadata = formatScopeMetadata(scope.metadata);
  if (metadata) parts.push(metadata);

  return parts.join(", ");
}

function formatLatency(latencyMs) {
  if (!isNonNegativeFinite(latencyMs)) return "";
  const formatted = latencyMs > 0 && latencyMs < 1
    ? latencyMs.toFixed(1)
    : String(Math.round(latencyMs));
  return `latency=${formatted}ms`;
}

function isNonNegativeFinite(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function formatFocusExplanation(focus) {
  if (!isRecord(focus)) return "";
  const parts = [];
  const hasSelected = isNonNegativeFinite(focus.selected);
  const hasCandidates = isNonNegativeFinite(focus.candidates);
  if (hasSelected && hasCandidates) {
    parts.push(`selected=${Math.trunc(focus.selected)}/${Math.trunc(focus.candidates)}`);
  } else if (hasSelected) {
    parts.push(`selected=${Math.trunc(focus.selected)}`);
  } else if (hasCandidates) {
    parts.push(`candidates=${Math.trunc(focus.candidates)}`);
  }

  const hasUsedBytes = isNonNegativeFinite(focus.used_bytes);
  const hasBudgetBytes = isNonNegativeFinite(focus.budget_bytes);
  if (hasUsedBytes && hasBudgetBytes) {
    parts.push(`bytes=${Math.trunc(focus.used_bytes)}/${Math.trunc(focus.budget_bytes)}`);
  } else if (hasUsedBytes) {
    parts.push(`bytes=${Math.trunc(focus.used_bytes)}`);
  } else if (hasBudgetBytes) {
    parts.push(`budget_bytes=${Math.trunc(focus.budget_bytes)}`);
  }

  if (isNonNegativeFinite(focus.depth_cap)) {
    parts.push(`depth_cap=${Math.trunc(focus.depth_cap)}`);
  }

  if (focus.rating_adjusted === true) {
    parts.push("rating_adjusted");
  }

  const focusDropped = isRecord(focus.dropped)
    ? Object.entries(focus.dropped)
      .filter(([, count]) => typeof count === "number" && Number.isFinite(count) && Math.trunc(count) > 0)
      .map(([key, count]) => `${key}=${Math.trunc(count)}`)
    : [];

  if (parts.length && focusDropped.length) {
    return `focus: ${parts.join(", ")} (dropped: ${focusDropped.join(", ")})`;
  }
  if (parts.length) {
    return `focus: ${parts.join(", ")}`;
  }
  if (focusDropped.length) {
    return `focus: dropped: ${focusDropped.join(", ")}`;
  }
  return "";
}

function formatExplanationFooter(explanation) {
  if (!isRecord(explanation)) return "";
  const flags = Object.entries(explanation)
    .filter(([, val]) => val === true)
    .map(([key]) => key);
  const dropped = isRecord(explanation.dropped)
    ? Object.entries(explanation.dropped)
      .filter(([, count]) => typeof count === "number" && Number.isFinite(count) && count > 0)
      .map(([key, count]) => `${key}=${count}`)
    : [];
  const scope = formatScope(explanation.scope);
  const focus = formatFocusExplanation(explanation.focus);
  const latency = formatLatency(explanation.latency_ms);
  const sections = [];
  if (flags.length) sections.push(flags.join(", "));
  if (dropped.length) sections.push(`dropped: ${dropped.join(", ")}`);
  if (scope) sections.push(scope);
  if (focus) sections.push(focus);
  if (latency) sections.push(latency);
  return sections.length ? `[explain: ${sections.join("; ")}]` : "";
}

function formatTruncatedLine(value) {
  const omitted = Number.isInteger(value.omitted_count) && value.omitted_count > 0
    ? value.omitted_count
    : 0;
  return omitted > 0 ? `[truncated: omitted=${omitted}]` : "[truncated]";
}

function hitRowId(row) {
  if (row.id != null && row.id !== "") return row.id;
  if (row.memory_id != null && row.memory_id !== "") return row.memory_id;
  return null;
}

function hitRowText(row) {
  if (typeof row.summary === "string") return row.summary;
  if (typeof row.document === "string") return row.document.replace(/\s+/g, " ").trim();
  if (typeof row.content === "string") return row.content.replace(/\s+/g, " ").trim();
  return null;
}

function isHitRow(row) {
  return isRecord(row)
    && typeof row.category === "string"
    && row.category.length > 0
    && hitRowId(row) != null
    && hitRowText(row) !== null;
}

function hitRowField(row, key) {
  if (typeof row[key] === "string" && row[key]) return row[key];
  if (isRecord(row.metadata) && typeof row.metadata[key] === "string") {
    const trimmed = row.metadata[key].trim();
    if (trimmed) return trimmed;
  }
  return "";
}

function cleanText(value) {
  return typeof value === "string" ? value.trim() : "";
}

function formatHistoryAudit(row) {
  const actor = cleanText(row.lifecycle_actor) || cleanText(row.modified_by) || cleanText(row.created_by);
  const reason = cleanText(row.lifecycle_reason);
  if (actor && reason) return `(by ${actor}: ${reason})`;
  if (actor) return `(by ${actor})`;
  if (reason) return `(${reason})`;
  return "";
}

function formatRelatedItemLine(row) {
  if (!isRecord(row)) return String(row);
  const category = cleanText(row.category);
  const id = hitRowId(row);
  if (!category || id == null) return JSON.stringify(row);
  if (row.missing === true) return `[${category}/${id}] [missing]`;
  if (row.inactive === true) return `[${category}/${id}] [inactive]`;
  const status = cleanText(row.lifecycle_status);
  const parts = [
    `[${category}/${id}]`,
    hitRowField(row, "recorded_at"),
    status ? `[${status}]` : "",
    hitRowText(row) ?? "",
    row.clipped ? "[clipped]" : "",
    hitRowField(row, "provenance"),
  ].filter(Boolean);
  return parts.join(" ");
}

function formatRelatedEnvelope(value) {
  const lines = [];
  if (value.related_to.length > 0) {
    lines.push("Related to:");
    for (const item of value.related_to) {
      lines.push(`  ${formatRelatedItemLine(item)}`);
    }
  }
  if (value.referenced_by.length > 0) {
    lines.push("Referenced by:");
    for (const item of value.referenced_by) {
      lines.push(`  ${formatRelatedItemLine(item)}`);
    }
  }
  if (value.truncated) {
    lines.push(formatTruncatedLine(value));
  }
  return lines.join("\n") || "No related memories";
}

function formatMemoriesEnvelope(value) {
  const defaultCategory = cleanText(value.category);
  const lines = value.memories.map(row => {
    const category = cleanText(row.category) || defaultCategory;
    const id = hitRowId(row);
    const prefix = category && id != null
      ? `[${category}/${id}]`
      : id != null
        ? `[${id}]`
        : category
          ? `[${category}]`
          : "";
    const lifecycleStatus = cleanText(row.lifecycle_status)
      || (isRecord(row.metadata) ? cleanText(row.metadata.lifecycle_status) : "");
    const showLifecycleStatus = Boolean(lifecycleStatus)
      && lifecycleStatus.toLowerCase() !== "active";
    const parts = [
      prefix,
      hitRowField(row, "recorded_at"),
      showLifecycleStatus ? `[${lifecycleStatus}]` : "",
      hitRowText(row) ?? "",
      row.clipped ? "[clipped]" : "",
      hitRowField(row, "provenance"),
    ].filter(Boolean);
    return parts.length ? parts.join(" ") : JSON.stringify(row);
  });
  const partialLine = formatPartialLine(value);
  if (partialLine) lines.unshift(partialLine);
  if (value.truncated) lines.push(formatTruncatedLine(value));
  return lines.join("\n") || "No memories";
}

function formatMessagesEnvelope(value) {
  const defaultCategory = cleanText(value.category);
  const lines = value.messages.map(row => {
    const category = cleanText(row.category) || defaultCategory;
    const id = hitRowId(row);
    const prefix = category && id != null
      ? `[${category}/${id}]`
      : id != null
        ? `[${id}]`
        : category
          ? `[${category}]`
          : "";
    const date = cleanText(hitRowField(row, "date"))
      || cleanText(hitRowField(row, "recorded_at"))
      || cleanText(hitRowField(row, "created_at"));
    const sender = cleanText(hitRowField(row, "sender"))
      || cleanText(hitRowField(row, "from"));
    const subject = cleanText(hitRowField(row, "subject"));
    const text = hitRowText(row) ?? "";
    const content = subject && text
      ? `${subject}: ${text}`
      : subject || text;
    const parts = [
      prefix,
      date,
      sender,
      content,
      row.clipped ? "[clipped]" : "",
    ].filter(Boolean);
    return parts.length ? parts.join(" ") : JSON.stringify(row);
  });
  const partialLine = formatPartialLine(value);
  if (partialLine) lines.unshift(partialLine);
  if (value.truncated) lines.push(formatTruncatedLine(value));
  return lines.join("\n") || "No messages";
}

function textOutput(value) {
  const history = !Array.isArray(value) && value?.results == null && Array.isArray(value?.items);
  const rows = Array.isArray(value) ? value : history ? value.items : value?.results;
  if (Array.isArray(rows) && rows.every(isHitRow)) {
    const lines = rows.flatMap(row => {
      const lifecycleStatus = cleanText(row.lifecycle_status)
        || (isRecord(row.metadata) ? cleanText(row.metadata.lifecycle_status) : "");
      const showLifecycleStatus = Boolean(lifecycleStatus)
        && (history || lifecycleStatus.toLowerCase() !== "active");
      const summaryLine = [
        `[${row.category}/${hitRowId(row)}]`,
        hitRowField(row, "recorded_at"),
        showLifecycleStatus ? `[${lifecycleStatus}]` : "",
        hitRowText(row),
        row.clipped ? "[clipped]" : "",
        (history && formatHistoryAudit(row)) || hitRowField(row, "provenance"),
        formatHitExplanation(row.explanation),
      ].filter(Boolean).join(" ");
      if (!history) return [summaryLine];
      const diffLines = row.diff ? String(row.diff).split("\n").map(line => `  ${line}`) : [];
      if (row.diff_clipped === true) {
        diffLines.push("  [diff clipped]");
      }
      return [summaryLine, ...diffLines];
    });
    const partialLine = formatPartialLine(value);
    if (partialLine) lines.unshift(partialLine);
    const explainFooter = formatExplanationFooter(value?.explanation);
    if (explainFooter) lines.push(explainFooter);
    if (history && value.broken_link) lines.push("[broken history link]");
    if (value?.truncated) lines.push(formatTruncatedLine(value));
    return lines.join("\n") || "No results";
  }
  if (
    isRecord(value)
    && value.results == null
    && Array.isArray(value.memories)
    && value.memories.every(isRecord)
  ) {
    return formatMemoriesEnvelope(value);
  }
  if (
    isRecord(value)
    && value.results == null
    && Array.isArray(value.messages)
    && value.messages.every(isRecord)
  ) {
    return formatMessagesEnvelope(value);
  }
  if (
    isRecord(value)
    && Array.isArray(value.related_to)
    && Array.isArray(value.referenced_by)
  ) {
    return formatRelatedEnvelope(value);
  }
  if (
    isRecord(value)
    && value.status === "forgotten"
    && Array.isArray(value.derived_syntheses)
  ) {
    return formatForgetEnvelope(value);
  }
  if (
    isRecord(value)
    && Array.isArray(value.similar_memories)
  ) {
    return formatStoreSimilarEnvelope(value);
  }
  if (typeof value === "string") return value;
  return Object.entries(value ?? {}).map(([key, item]) =>
    `${key}: ${typeof item === "string" ? item : JSON.stringify(item)}`).join("\n");
}

function formatSimilarItemLine(row) {
  const base = formatRelatedItemLine(row);
  if (
    isRecord(row)
    && cleanText(row.category)
    && hitRowId(row) != null
    && typeof row.score === "number"
    && Number.isFinite(row.score)
  ) {
    return `${base} (score=${formatScore(row.score)})`;
  }
  return base;
}

function formatStoreSimilarEnvelope(value) {
  const category = cleanText(value.category);
  const id = hitRowId(value);
  let header;
  if (value.stored === false) {
    header = category ? `Dry run (not stored) [${category}]` : "Dry run (not stored)";
  } else {
    const prefix = category && id != null
      ? `Stored [${category}/${id}]`
      : id != null
        ? `Stored [${id}]`
        : category
          ? `Stored [${category}]`
          : "Memory stored";
    const summary = cleanText(hitRowText(value));
    header = summary ? `${prefix} ${summary}` : prefix;
  }

  const lines = [header];
  const unavailable = value.similar_check_status === "unavailable";
  if (unavailable) {
    lines.push("Warning: similar memory lookup was unavailable.");
  }

  const similar = value.similar_memories;
  if (similar.length > 0) {
    lines.push(`Similar memories (${similar.length}):`);
    for (const item of similar) {
      lines.push(`  ${formatSimilarItemLine(item)}`);
    }
  } else if (!unavailable) {
    lines.push("No similar memories found.");
  }

  return lines.join("\n");
}

function formatForgetEnvelope(value) {
  const category = cleanText(value.category);
  const id = hitRowId(value);
  const header = category && id != null
    ? `Forgotten [${category}/${id}]`
    : "Memory forgotten";
  const lines = [header];
  const derived = value.derived_syntheses.filter(isRecord);
  const hasArchiveLists = Array.isArray(value.archived_derived_syntheses)
    || Array.isArray(value.failed_derived_syntheses);
  const archived = Array.isArray(value.archived_derived_syntheses)
    ? value.archived_derived_syntheses.filter(isRecord)
    : [];
  const failed = Array.isArray(value.failed_derived_syntheses)
    ? value.failed_derived_syntheses.filter(isRecord)
    : [];

  if (value.derived_syntheses_lookup_unavailable === true) {
    lines.push("Warning: derived synthesis lookup was unavailable; review related syntheses manually.");
    return lines.join("\n");
  }

  if (hasArchiveLists) {
    if (archived.length > 0) {
      const noun = archived.length === 1 ? "synthesis" : "syntheses";
      lines.push(`Archived ${archived.length} derived ${noun}:`);
      for (const item of archived) {
        lines.push(`  ${formatRelatedItemLine(item)}`);
      }
    }
    if (failed.length > 0) {
      const noun = failed.length === 1 ? "synthesis" : "syntheses";
      lines.push(`Warning: failed to archive ${failed.length} derived ${noun}:`);
      for (const item of failed) {
        const itemCategory = cleanText(item.category) || "agent";
        const itemId = hitRowId(item) ?? "unknown";
        const err = cleanText(item.error) || "archive failed";
        lines.push(`  [${itemCategory}/${itemId}] ${err}`);
      }
    }
    if (value.derived_syntheses_truncated) {
      lines.push("Warning: derived synthesis lookup was truncated; additional active derived syntheses may still reference this note.");
    }
    return lines.join("\n");
  }

  if (derived.length > 0) {
    const noun = derived.length === 1
      ? "active derived synthesis still references"
      : "active derived syntheses still reference";
    lines.push(`Warning: ${derived.length} ${noun} this note:`);
    for (const item of derived) {
      lines.push(`  ${formatRelatedItemLine(item)}`);
    }
    if (value.derived_syntheses_truncated) {
      lines.push("  [truncated: more derived syntheses may exist]");
    }
  }
  return lines.join("\n");
}

function pruneNullAndZero(obj) {
  const pruned = {};
  for (const [key, val] of Object.entries(obj)) {
    if (val === null || val === undefined || val === 0) continue;
    pruned[key] = val;
  }
  return pruned;
}

function updateEvictionCounts(bounded, omittedCount, baseTokenBudget, pruneZeros) {
  bounded.omitted_count = omittedCount;
  if (!isRecord(bounded.explanation)) return;
  const tokenBudget = baseTokenBudget + omittedCount;
  const dropped = isRecord(bounded.explanation.dropped) ? { ...bounded.explanation.dropped } : {};
  if (pruneZeros && tokenBudget === 0) {
    delete dropped.token_budget;
  } else {
    dropped.token_budget = tokenBudget;
  }
  bounded.explanation = { ...bounded.explanation, dropped };
}

const LIST_CLIP_FIELDS = ["summary", "document", "content"];

function findClipField(item, fields) {
  if (!isRecord(item)) return null;
  for (const field of fields) {
    if (typeof item[field] === "string" && item[field].length > 0) {
      return field;
    }
  }
  return null;
}

function findMaxFittingCount(total, tryCount) {
  let low = 0;
  let step = 1;
  while (step <= total && tryCount(step)) {
    low = step;
    if (step === total) break;
    step = Math.min(total, step * 2);
  }
  let high = low === total ? total : Math.min(total, step - 1);
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    if (tryCount(mid)) {
      low = mid;
    } else {
      high = mid - 1;
    }
  }
  return low;
}

function findMaxFittingPrefix(text, trySlice) {
  const chars = [...text];
  let low = 0;
  let high = Math.max(0, chars.length - 1);
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    if (trySlice(chars.slice(0, mid).join("") + "…", mid)) {
      low = mid;
    } else {
      high = mid - 1;
    }
  }
  return low;
}

function truncateListEnvelope(envelope, field, serialize, fits, { syncCount = false } = {}) {
  const source = envelope[field];
  const total = source.length;
  const bounded = { ...envelope, [field]: [], truncated: true, omitted_count: total };
  const trackCount = syncCount && typeof envelope.count === "number";
  if (trackCount) bounded.count = 0;

  let lastFit = serialize(bounded);
  if (!fits(lastFit)) {
    throw new Error("increase --max-tokens to fit result metadata");
  }

  const low = findMaxFittingCount(total, count => {
    bounded[field] = source.slice(0, count);
    bounded.omitted_count = total - count;
    if (trackCount) bounded.count = count;
    const candidate = serialize(bounded);
    if (fits(candidate)) {
      lastFit = candidate;
      return true;
    }
    return false;
  });

  if (low < total) {
    const item = source[low];
    const clipField = findClipField(item, LIST_CLIP_FIELDS);
    if (clipField) {
      bounded[field] = source.slice(0, low);
      findMaxFittingPrefix(item[clipField], clipped => {
        bounded[field].push({ ...item, [clipField]: clipped, clipped: true });
        bounded.omitted_count = total - bounded[field].length;
        if (trackCount) bounded.count = bounded[field].length;
        const candidate = serialize(bounded);
        bounded[field].pop();
        if (fits(candidate)) {
          lastFit = candidate;
          return true;
        }
        return false;
      });
    }
  }
  return lastFit;
}

function truncateRelatedEnvelope(envelope, serialize, fits) {
  const relatedTo = envelope.related_to;
  const referencedBy = envelope.referenced_by;
  const total = relatedTo.length + referencedBy.length;
  const bounded = {
    ...envelope,
    related_to: [],
    referenced_by: [],
    truncated: true,
    omitted_count: total,
  };

  let lastFit = serialize(bounded);
  if (!fits(lastFit)) {
    throw new Error("increase --max-tokens to fit result metadata");
  }

  const low = findMaxFittingCount(total, count => {
    const keptRelated = Math.min(count, relatedTo.length);
    const keptReferenced = Math.max(0, count - relatedTo.length);
    bounded.related_to = relatedTo.slice(0, keptRelated);
    bounded.referenced_by = referencedBy.slice(0, keptReferenced);
    bounded.omitted_count = total - count;
    const candidate = serialize(bounded);
    if (fits(candidate)) {
      lastFit = candidate;
      return true;
    }
    return false;
  });

  if (low < total) {
    const inRelated = low < relatedTo.length;
    const targetField = inRelated ? "related_to" : "referenced_by";
    const item = inRelated ? relatedTo[low] : referencedBy[low - relatedTo.length];
    const clipField = findClipField(item, LIST_CLIP_FIELDS);
    if (clipField) {
      bounded.related_to = relatedTo.slice(0, Math.min(low, relatedTo.length));
      bounded.referenced_by = referencedBy.slice(0, Math.max(0, low - relatedTo.length));
      findMaxFittingPrefix(item[clipField], clipped => {
        bounded[targetField].push({ ...item, [clipField]: clipped, clipped: true });
        bounded.omitted_count = total - (bounded.related_to.length + bounded.referenced_by.length);
        const candidate = serialize(bounded);
        bounded[targetField].pop();
        if (fits(candidate)) {
          lastFit = candidate;
          return true;
        }
        return false;
      });
    }
  }
  return lastFit;
}

function truncateTextEnvelope(envelope, field, serialize, fits, { adjustNextOffset = false } = {}) {
  const hasNumericOffset = adjustNextOffset
    && typeof envelope.offset === "number"
    && Number.isFinite(envelope.offset);
  const bounded = {
    ...envelope,
    [field]: "",
    truncated: true,
    clipped: true,
    ...(hasNumericOffset ? { next_offset: envelope.offset } : {}),
  };

  let lastFit = serialize(bounded);
  if (!fits(lastFit)) {
    throw new Error("increase --max-tokens to fit result metadata");
  }

  const kept = findMaxFittingPrefix(envelope[field], (clipped, keptCodePoints) => {
    bounded[field] = clipped;
    if (hasNumericOffset) {
      bounded.next_offset = envelope.offset + keptCodePoints;
    }
    const candidate = serialize(bounded);
    if (fits(candidate)) {
      lastFit = candidate;
      return true;
    }
    return false;
  });
  // An empty slice would repeat next_offset, so a caller paging by it would never advance.
  if (!kept) throw new Error("increase --max-tokens to fit result metadata");
  return lastFit;
}

export async function render(value, format, budget) {
  const serialize = format === "text"
    ? item => textOutput(item).replace(/[\u0000-\u0008\u000b-\u001f\u007f-\u009f]/g, " ")
    : item => JSON.stringify(item, null, format === "json" ? 2 : 0);
  const output = serialize(value);
  if (!budget) return output;
  if (Buffer.byteLength(output, "utf8") + 1 <= budget) return output;
  const { countTokens, createIncrementalCounter } = await import("gpt-tokenizer/encoding/o200k_base");
  const tokenizerOptions = { disallowedSpecial: new Set() };
  if (countTokens(output + "\n", tokenizerOptions) <= budget) return output;
  const envelope = Array.isArray(value) ? { results: value } : value;
  const counter = createIncrementalCounter(tokenizerOptions);
  const fits = text => counter.update(text + "\n") <= budget;

  if (isRecord(envelope) && !Array.isArray(envelope.results)) {
    if (Array.isArray(envelope.memories)) {
      return truncateListEnvelope(envelope, "memories", serialize, fits);
    }
    if (Array.isArray(envelope.items)) {
      return truncateListEnvelope(envelope, "items", serialize, fits, { syncCount: true });
    }
    if (Array.isArray(envelope.messages)) {
      return truncateListEnvelope(envelope, "messages", serialize, fits);
    }
    if (Array.isArray(envelope.related_to) && Array.isArray(envelope.referenced_by)) {
      return truncateRelatedEnvelope(envelope, serialize, fits);
    }
    if (typeof envelope.text === "string") {
      return truncateTextEnvelope(envelope, "text", serialize, fits, { adjustNextOffset: true });
    }
    if (typeof envelope.document === "string") {
      return truncateTextEnvelope(envelope, "document", serialize, fits);
    }
  }
  if (!Array.isArray(envelope?.results)) {
    throw new Error("response exceeds --max-tokens, reduce --limit or request a smaller range");
  }
  const total = envelope.results.length;
  const baseTokenBudget = isRecord(envelope.explanation) && isRecord(envelope.explanation.dropped)
    && typeof envelope.explanation.dropped.token_budget === "number"
    ? envelope.explanation.dropped.token_budget
    : 0;
  let pruneZeros = false;
  const bounded = { ...envelope, results: [], truncated: true };
  if (isRecord(envelope.explanation)) {
    bounded.explanation = {
      ...envelope.explanation,
      ...(isRecord(envelope.explanation.dropped) ? { dropped: { ...envelope.explanation.dropped } } : {}),
    };
  }
  updateEvictionCounts(bounded, total, baseTokenBudget, pruneZeros);
  let lastFit = serialize(bounded);
  let baseFits = fits(lastFit);
  if (!baseFits && isRecord(bounded.explanation)) {
    pruneZeros = true;
    const prunedExplanation = { ...bounded.explanation };
    if (isRecord(prunedExplanation.scope)) {
      prunedExplanation.scope = pruneNullAndZero(prunedExplanation.scope);
    }
    if (isRecord(prunedExplanation.dropped)) {
      prunedExplanation.dropped = pruneNullAndZero(prunedExplanation.dropped);
    }
    if (isRecord(prunedExplanation.focus)) {
      const prunedFocus = { ...prunedExplanation.focus };
      if (isRecord(prunedFocus.dropped)) {
        prunedFocus.dropped = pruneNullAndZero(prunedFocus.dropped);
      }
      prunedExplanation.focus = prunedFocus;
    }
    bounded.explanation = prunedExplanation;
    updateEvictionCounts(bounded, total, baseTokenBudget, pruneZeros);
    lastFit = serialize(bounded);
    baseFits = fits(lastFit);
    if (!baseFits) {
      const { scope: _scope, focus: _focus, ...rest } = bounded.explanation;
      bounded.explanation = { ...rest, compacted: true };
      updateEvictionCounts(bounded, total, baseTokenBudget, pruneZeros);
      lastFit = serialize(bounded);
      baseFits = fits(lastFit);
    }
  }
  if (!baseFits) throw new Error("increase --max-tokens to fit result metadata");

  const low = findMaxFittingCount(total, count => {
    bounded.results = envelope.results.slice(0, count);
    updateEvictionCounts(bounded, total - count, baseTokenBudget, pruneZeros);
    const candidate = serialize(bounded);
    if (fits(candidate)) {
      lastFit = candidate;
      return true;
    }
    return false;
  });

  if (low < total) {
    const hit = envelope.results[low];
    const clipField = findClipField(hit, LIST_CLIP_FIELDS);
    if (clipField) {
      bounded.results = envelope.results.slice(0, low);
      findMaxFittingPrefix(hit[clipField], clipped => {
        bounded.results.push({ ...hit, [clipField]: clipped, clipped: true });
        updateEvictionCounts(bounded, total - bounded.results.length, baseTokenBudget, pruneZeros);
        const clippedCandidate = serialize(bounded);
        bounded.results.pop();
        if (fits(clippedCandidate)) {
          lastFit = clippedCandidate;
          return true;
        }
        return false;
      });
    }
  }
  return lastFit;
}
