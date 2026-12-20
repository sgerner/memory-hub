// Keep ranked hits intact whenever possible, including their lookup keys.
export function contextBundle(response) {
  const envelope = Array.isArray(response) ? { results: response } : response;
  const seen = new Set();
  const results = envelope.results.filter(({ category, id }) => {
    const key = JSON.stringify([category, String(id)]);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  return { ...envelope, results };
}

function textOutput(value) {
  const rows = Array.isArray(value) ? value : value?.results;
  if (Array.isArray(rows) && rows.every(row => typeof row?.summary === "string" && row.category && row.id != null)) {
    const lines = rows.map(row => [
      `[${row.category}/${row.id}]`, row.recorded_at, row.summary, row.provenance,
    ].filter(Boolean).join(" "));
    if (value.partial) lines.unshift("[partial results]");
    if (value.truncated) lines.push("[truncated]");
    return lines.join("\n") || "No results";
  }
  if (typeof value === "string") return value;
  return Object.entries(value ?? {}).map(([key, item]) =>
    `${key}: ${typeof item === "string" ? item : JSON.stringify(item)}`).join("\n");
}

export async function render(value, format, budget) {
  const serialize = format === "text"
    ? item => textOutput(item).replace(/[\u0000-\u0008\u000b-\u001f\u007f-\u009f]/g, " ")
    : item => JSON.stringify(item, null, format === "json" ? 2 : 0);
  const output = serialize(value);
  if (!budget) return output;
  const { countTokens } = await import("gpt-tokenizer/encoding/o200k_base");
  const fits = text => countTokens(text + "\n", { disallowedSpecial: new Set() }) <= budget;
  if (fits(output)) return output;
  const envelope = Array.isArray(value) ? { results: value } : value;
  if (!Array.isArray(envelope?.results)) {
    throw new Error("response exceeds --max-tokens, reduce --limit or request a smaller range");
  }
  const bounded = { ...envelope, results: [], truncated: true };
  if (!fits(serialize(bounded))) throw new Error("increase --max-tokens to fit result metadata");
  for (const hit of envelope.results) {
    bounded.results.push(hit);
    if (fits(serialize(bounded))) continue;
    bounded.results.pop();
    if (typeof hit?.summary === "string" && hit.summary.length <= 1024) {
      const chars = [...hit.summary];
      let low = 0, high = chars.length;
      while (low < high) {
        const mid = Math.ceil((low + high) / 2);
        bounded.results.push({ ...hit, summary: chars.slice(0, mid).join("") + "…" });
        if (fits(serialize(bounded))) low = mid;
        else high = mid - 1;
        bounded.results.pop();
      }
      if (low) bounded.results.push({ ...hit, summary: chars.slice(0, low).join("") + "…" });
    }
    break;
  }
  return serialize(bounded);
}
