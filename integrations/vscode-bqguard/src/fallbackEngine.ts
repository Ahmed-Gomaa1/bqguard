/**
 * Zero-Python built-in SQL FinOps analyzer & surgical auto-fixer for instant VS Code diagnostics.
 *
 * Used automatically whenever the full Python `bqguard` CLI is not installed yet (or on unsaved
 * `untitled:` SQL tabs), so the extension works out-of-the-box in < 2ms with zero setup.
 */

export interface FallbackFinding {
  rule_id: string;
  rule_name: string;
  severity: "error" | "warning" | "info";
  confidence: "high" | "medium" | "low";
  line: number;
  message: string;
  suggestion: string;
  estimated_savings_per_run_usd?: number | null;
}

export interface TableMetaLite {
  name: string;
  shortName: string;
  sizeGb: number;
  partitionColumn?: string;
  partitionDataType?: string;
}

export interface FallbackFixResult {
  changed: boolean;
  fixedSql: string;
  changes: string[];
}

const PRICE_PER_TB_USD = 6.25;

/**
 * Replace SQL comments (`-- ...`, `/* ... *\/`) and string literals (`'...'`, `"..."`)
 * with spaces while preserving exact string length and every `\r`/`\n` newline.
 * Backticked BigQuery identifiers (`` `proj.ds.tbl` ``) are preserved intact.
 */
export function maskSqlNonCode(sql: string): string {
  const out = new Array<string>(sql.length);
  let i = 0;
  const n = sql.length;

  while (i < n) {
    const ch = sql[i];
    const next = i + 1 < n ? sql[i + 1] : "";

    // Line comment: -- ... until newline
    if (ch === "-" && next === "-") {
      while (i < n && sql[i] !== "\n" && sql[i] !== "\r") {
        out[i++] = " ";
      }
      continue;
    }

    // Block comment: /* ... */
    if (ch === "/" && next === "*") {
      out[i++] = " ";
      out[i++] = " ";
      while (i < n) {
        if (sql[i] === "*" && i + 1 < n && sql[i + 1] === "/") {
          out[i++] = " ";
          out[i++] = " ";
          break;
        }
        out[i] = sql[i] === "\n" || sql[i] === "\r" ? sql[i] : " ";
        i++;
      }
      continue;
    }

    // Single or double-quoted string literal (handle '' and \' escapes)
    if (ch === "'" || ch === '"') {
      const quote = ch;
      out[i++] = " ";
      while (i < n) {
        const c = sql[i];
        if (c === "\\" && i + 1 < n) {
          out[i++] = " ";
          out[i] = sql[i] === "\n" || sql[i] === "\r" ? sql[i] : " ";
          i++;
          continue;
        }
        if (c === quote) {
          out[i++] = " ";
          if (i < n && sql[i] === quote) {
            out[i++] = " ";
            continue;
          }
          break;
        }
        out[i] = c === "\n" || c === "\r" ? c : " ";
        i++;
      }
      continue;
    }

    out[i] = ch;
    i++;
  }

  return out.join("");
}

/** Convert a 0-based character offset to a 1-based line number. */
function offsetToLine(text: string, offset: number): number {
  let line = 1;
  const limit = Math.min(offset, text.length);
  for (let i = 0; i < limit; i++) {
    if (text[i] === "\n") line++;
  }
  return line;
}

/** Lightweight parser for bqguard offline metadata.yaml snapshots. */
export function parseMetadataYamlLite(yamlText: string): Map<string, TableMetaLite> {
  const map = new Map<string, TableMetaLite>();
  if (!yamlText || !yamlText.trim()) return map;

  let current: Partial<TableMetaLite> | null = null;
  const commit = (): void => {
    if (current?.name) {
      const norm = current.name.replace(/[`"'\s]/g, "").toLowerCase();
      const shortName = norm.split(".").pop() || norm;
      const entry: TableMetaLite = {
        name: norm,
        shortName,
        sizeGb: typeof current.sizeGb === "number" ? current.sizeGb : 0,
        partitionColumn: current.partitionColumn?.toLowerCase(),
        partitionDataType: current.partitionDataType?.toUpperCase(),
      };
      map.set(norm, entry);
      if (!map.has(shortName)) map.set(shortName, entry);
    }
  };

  for (const rawLine of yamlText.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const nameMatch = line.match(/^-\s*name\s*:\s*["']?([^"'\s#]+)["']?/i);
    if (nameMatch) {
      commit();
      current = { name: nameMatch[1] };
      continue;
    }
    if (!current) continue;
    const sizeMatch = line.match(/^size_gb\s*:\s*([0-9]+(?:\.[0-9]+)?)/i);
    if (sizeMatch) current.sizeGb = parseFloat(sizeMatch[1]);
    const partColMatch = line.match(/^partition_column\s*:\s*["']?([A-Za-z0-9_]+)["']?/i);
    if (partColMatch) current.partitionColumn = partColMatch[1];
    const partTypeMatch = line.match(/^partition_data_type\s*:\s*["']?([A-Za-z0-9_]+)["']?/i);
    if (partTypeMatch) current.partitionDataType = partTypeMatch[1];
  }
  commit();
  return map;
}

function extractInlineIgnores(lines: string[]): {
  fileWideAll: boolean;
  fileWideRules: Set<string>;
  lineAll: Set<number>;
  lineRules: Map<number, Set<string>>;
} {
  const fileWideRules = new Set<string>();
  const lineAll = new Set<number>();
  const lineRules = new Map<number, Set<string>>();
  let fileWideAll = false;
  let seenCode = false;

  const ignoreRe =
    /(?:--|\/\*)\s*bqguard\s*:\s*ignore(?:-file)?(?:=([A-Za-z0-9_]+(?:\s*,\s*[A-Za-z0-9_]+)*))?/i;

  lines.forEach((line, idx) => {
    const lineNo = idx + 1;
    const trimmed = line.trim();
    const isCommentOrBlank = !trimmed || trimmed.startsWith("--") || trimmed.startsWith("/*");
    const m = line.match(ignoreRe);
    if (m) {
      const rules = new Set<string>();
      if (m[1]) {
        for (const tok of m[1].replace("*/", "").split(",")) {
          const clean = tok.trim().toUpperCase();
          if (clean) rules.add(clean);
        }
      }
      if (!seenCode && line.toLowerCase().includes("ignore-file")) {
        if (rules.size > 0) rules.forEach((r) => fileWideRules.add(r));
        else fileWideAll = true;
      } else if (rules.size > 0) {
        const existing = lineRules.get(lineNo) ?? new Set<string>();
        rules.forEach((r) => existing.add(r));
        lineRules.set(lineNo, existing);
      } else {
        lineAll.add(lineNo);
      }
    }
    if (!isCommentOrBlank) seenCode = true;
  });

  return { fileWideAll, fileWideRules, lineAll, lineRules };
}

function isIgnored(
  ignores: ReturnType<typeof extractInlineIgnores>,
  ruleId: string,
  lineNo: number
): boolean {
  const code = ruleId.toUpperCase();
  if (ignores.fileWideAll || ignores.fileWideRules.has(code)) return true;
  for (const checkLn of [lineNo, lineNo - 1]) {
    if (ignores.lineAll.has(checkLn)) return true;
    if (ignores.lineRules.get(checkLn)?.has(code)) return true;
  }
  return false;
}

function findReferencedTables(maskedSql: string, meta: Map<string, TableMetaLite>): TableMetaLite[] {
  const found: TableMetaLite[] = [];
  const seen = new Set<string>();
  const re = /\b(?:FROM|JOIN)\s+`?([A-Za-z0-9_.-]+)`?/gi;
  let m: RegExpExecArray | null;
  while ((m = re.exec(maskedSql)) !== null) {
    const raw = m[1].toLowerCase();
    const shortName = raw.split(".").pop() || raw;
    const entry = meta.get(raw) ?? meta.get(shortName);
    if (entry && !seen.has(entry.name)) {
      seen.add(entry.name);
      found.push(entry);
    }
  }
  return found;
}

function estimateFullScanUsd(sizeGb: number): number {
  return Math.round((sizeGb / 1024.0) * PRICE_PER_TB_USD * 100) / 100;
}

interface CteBodySpan {
  start: number; // char index just after `(`
  end: number;   // char index of matching `)`
}

/** Locate exact CTE body spans (`WITH name AS (...)`, `, name2 AS (...)`) in masked SQL. */
function findCteBodies(maskedSql: string): CteBodySpan[] {
  const spans: CteBodySpan[] = [];
  const cteHeaderRe = /\b(?:WITH(?:\s+RECURSIVE)?|,)\s+[`"]?[A-Za-z_][A-Za-z0-9_]*[`"]?\s+AS\s*\(/gi;
  let m: RegExpExecArray | null;

  while ((m = cteHeaderRe.exec(maskedSql)) !== null) {
    const openIdx = m.index + m[0].length - 1;
    let depth = 1;
    let j = openIdx + 1;
    while (j < maskedSql.length && depth > 0) {
      if (maskedSql[j] === "(") depth++;
      else if (maskedSql[j] === ")") depth--;
      j++;
    }
    if (depth === 0) {
      spans.push({ start: openIdx + 1, end: j - 1 });
    }
  }
  return spans;
}

interface CteOrderBySpan {
  start: number; // start of `ORDER BY`
  end: number;   // end of ORDER BY expression list (before `)` / `LIMIT` / `;`)
  line: number;
}

/**
 * Find `ORDER BY` clauses at depth 0 of a CTE body that have NO `LIMIT`/`FETCH`/`OFFSET`.
 * Ignores `ORDER BY` inside window `OVER (...)` or nested subqueries because their paren depth > 0.
 */
function findWastedCteOrderBys(maskedSql: string): CteOrderBySpan[] {
  const results: CteOrderBySpan[] = [];
  const cteBodies = findCteBodies(maskedSql);

  for (const body of cteBodies) {
    const slice = maskedSql.slice(body.start, body.end);
    let depth = 0;
    let i = 0;

    while (i < slice.length) {
      const ch = slice[i];
      if (ch === "(") {
        depth++;
        i++;
        continue;
      }
      if (ch === ")") {
        depth = Math.max(0, depth - 1);
        i++;
        continue;
      }

      if (depth === 0) {
        const tail = slice.slice(i);
        const obMatch = tail.match(/^ORDER\s+BY\b/i);
        const prevChar = i > 0 ? slice[i - 1] : " ";
        if (obMatch && !/[A-Za-z0-9_]/.test(prevChar)) {
          const obStartInSlice = i;
          // Scan forward at depth 0 until LIMIT/OFFSET/FETCH/UNION/EXCEPT/INTERSECT/; or end of CTE body
          let k = i + obMatch[0].length;
          let innerDepth = 0;
          let hasLimit = false;
          let clauseEndInSlice = slice.length;

          while (k < slice.length) {
            if (slice[k] === "(") {
              innerDepth++;
              k++;
              continue;
            }
            if (slice[k] === ")") {
              innerDepth = Math.max(0, innerDepth - 1);
              k++;
              continue;
            }
            if (innerDepth === 0) {
              const prev = k > 0 ? slice[k - 1] : " ";
              if (!/[A-Za-z0-9_]/.test(prev)) {
                const rest = slice.slice(k);
                if (/^(?:LIMIT|FETCH|OFFSET)\b/i.test(rest)) {
                  hasLimit = true;
                  clauseEndInSlice = k;
                  break;
                }
                if (/^(?:UNION|EXCEPT|INTERSECT)\b/i.test(rest) || slice[k] === ";") {
                  clauseEndInSlice = k;
                  break;
                }
              }
            }
            k++;
          }

          if (!hasLimit) {
            // Trim trailing whitespace from the ORDER BY span
            let trimmedEnd = clauseEndInSlice;
            while (trimmedEnd > obStartInSlice && /\s/.test(slice[trimmedEnd - 1])) {
              trimmedEnd--;
            }
            results.push({
              start: body.start + obStartInSlice,
              end: body.start + trimmedEnd,
              line: offsetToLine(maskedSql, body.start + obStartInSlice),
            });
          }

          i = clauseEndInSlice;
          continue;
        }
      }
      i++;
    }
  }

  return results;
}

/**
 * Determine whether a character offset in masked SQL lies inside a filter clause
 * (`WHERE`, `ON`, `HAVING`) rather than a `SELECT` projection list.
 */
function isInFilterClause(maskedSql: string, offset: number): boolean {
  // Walk backwards at the same paren depth to find the nearest clause keyword
  let depth = 0;
  let i = offset - 1;
  while (i >= 0) {
    const ch = maskedSql[i];
    if (ch === ")") {
      depth++;
      i--;
      continue;
    }
    if (ch === "(") {
      if (depth === 0) {
        // Reached enclosing `(` (e.g. CTE or subquery start) without seeing WHERE
        return false;
      }
      depth--;
      i--;
      continue;
    }
    if (depth === 0 && /[A-Za-z]/.test(ch)) {
      let start = i;
      while (start > 0 && /[A-Za-z0-9_]/.test(maskedSql[start - 1])) start--;
      const word = maskedSql.slice(start, i + 1).toUpperCase();
      if (word === "WHERE" || word === "HAVING" || word === "ON") {
        return true;
      }
      if (word === "SELECT" || word === "FROM" || word === "SET" || word === "VALUES") {
        return false;
      }
      i = start - 1;
      continue;
    }
    i--;
  }
  return false;
}

/** Check if a `SELECT DISTINCT` at `selectIdx` has a `GROUP BY` in the SAME SELECT block. */
function selectHasGroupByInSameBlock(maskedSql: string, selectIdx: number): boolean {
  let depth = 0;
  let i = selectIdx + 6; // skip `SELECT`
  while (i < maskedSql.length) {
    const ch = maskedSql[i];
    if (ch === "(") {
      depth++;
      i++;
      continue;
    }
    if (ch === ")") {
      if (depth === 0) return false;
      depth--;
      i++;
      continue;
    }
    if (depth === 0) {
      if (ch === ";") return false;
      const prev = i > 0 ? maskedSql[i - 1] : " ";
      if (!/[A-Za-z0-9_]/.test(prev)) {
        const rest = maskedSql.slice(i);
        if (/^GROUP\s+BY\b/i.test(rest)) return true;
        if (/^(?:UNION|EXCEPT|INTERSECT|SELECT)\b/i.test(rest)) return false;
      }
    }
    i++;
  }
  return false;
}

/** Run lightweight zero-Python FinOps analysis directly in TypeScript. */
export function analyzeSqlFallback(
  sql: string,
  metadataYaml = "",
  minTableSizeGb = 1.0
): FallbackFinding[] {
  const cleanSql = sql.replace(/^\uFEFF/, "");
  if (!cleanSql.trim()) return [];

  const maskedSql = maskSqlNonCode(cleanSql);
  const rawLines = cleanSql.split(/\r?\n/);
  const maskedLines = maskedSql.split(/\r?\n/);
  const ignores = extractInlineIgnores(rawLines);
  const meta = parseMetadataYamlLite(metadataYaml);
  const tables = findReferencedTables(maskedSql, meta);
  const largeTables = tables.filter((t) => t.sizeGb >= minTableSizeGb);
  const allSmallKnown = tables.length > 0 && largeTables.length === 0;
  const heaviestTable = [...largeTables].sort((a, b) => b.sizeGb - a.sizeGb)[0];

  const findings: FallbackFinding[] = [];
  const push = (f: FallbackFinding): void => {
    if (!isIgnored(ignores, f.rule_id, f.line)) {
      findings.push(f);
    }
  };

  // --- BQ001: SELECT * (ignore COUNT(*), small known tables, comments/strings) ---
  if (!allSmallKnown) {
    for (let i = 0; i < maskedLines.length; i++) {
      const codeOnly = maskedLines[i];
      const upper = codeOnly.toUpperCase();
      let matchLine: number | null = null;

      if (
        /\bSELECT\b/.test(upper) &&
        /(?:SELECT\s+(?:DISTINCT\s+)?(?:[A-Za-z0-9_]+\.)?\*(?!\s*\)))/i.test(codeOnly) &&
        !/COUNT\s*\(\s*\*\s*\)/i.test(codeOnly)
      ) {
        matchLine = i + 1;
      } else if (
        /^\s*(?:[A-Za-z0-9_]+\.)?\*\s*,?\s*$/.test(codeOnly) &&
        i > 0 &&
        /\bSELECT\b/i.test(maskedLines[i - 1])
      ) {
        matchLine = i; // align with SELECT line (matches Python sqlglot AST)
      }

      if (matchLine !== null) {
        const knownLarge = Boolean(heaviestTable);
        const beforeUsd = heaviestTable ? estimateFullScanUsd(heaviestTable.sizeGb) : null;
        const savingsUsd = beforeUsd ? Math.round(beforeUsd * 0.5 * 100) / 100 : null;
        push({
          rule_id: "BQ001",
          rule_name: "no-select-star",
          severity: knownLarge ? "error" : "warning",
          confidence: knownLarge ? "high" : "medium",
          line: matchLine,
          message: heaviestTable
            ? `\`SELECT *\` reads every column from \`${heaviestTable.name}\` (${heaviestTable.sizeGb.toFixed(1)} GB), inflating bytes billed.`
            : "`SELECT *` reads every column from a columnar table (size unknown — add metadata.yaml for size-aware filtering).",
          suggestion: "Explicitly list only the columns required by downstream consumers.",
          estimated_savings_per_run_usd: savingsUsd,
        });
      }
    }
  }

  // --- BQ003: Non-SARGable predicate in WHERE/ON/HAVING ---
  const bq3Patterns: Array<{ re: RegExp; hasYear: boolean }> = [
    { re: /\bEXTRACT\s*\(\s*YEAR\s+FROM\s+([A-Za-z0-9_.]+)\s*\)\s*=\s*(\d{4})\b/gi, hasYear: true },
    { re: /\bYEAR\s*\(\s*([A-Za-z0-9_.]+)\s*\)\s*=\s*(\d{4})\b/gi, hasYear: true },
    { re: /\b(?:DATE|TO_DATE)\s*\(\s*([A-Za-z0-9_.]+)(?:\s*,\s*[^)]+)?\)\s*=/gi, hasYear: false },
  ];
  const bq3ReportedLines = new Set<number>();

  for (const { re, hasYear } of bq3Patterns) {
    let m: RegExpExecArray | null;
    while ((m = re.exec(maskedSql)) !== null) {
      if (!isInFilterClause(maskedSql, m.index)) continue;
      // For DATE/TO_DATE, verify original SQL has a quoted YYYY-MM-DD right after `=`
      if (!hasYear) {
        const rawAfter = cleanSql.slice(m.index + m[0].length);
        if (!/^\s*['"]\d{4}-\d{2}-\d{2}['"]/.test(rawAfter)) continue;
      }
      const lineNo = offsetToLine(maskedSql, m.index);
      if (bq3ReportedLines.has(lineNo)) continue;
      bq3ReportedLines.add(lineNo);

      const col = m[1].trim();
      const year = hasYear ? m[2] : undefined;
      const nextYear = year ? String(parseInt(year, 10) + 1) : "";
      const knownLarge = Boolean(heaviestTable);
      const beforeUsd = heaviestTable ? estimateFullScanUsd(heaviestTable.sizeGb) : null;
      const savingsUsd = beforeUsd ? Math.round(beforeUsd * 0.96 * 100) / 100 : null;
      const suggestion = year
        ? `Rewrite as a SARGable range: \`${col} >= '${year}-01-01' AND ${col} < '${nextYear}-01-01'\``
        : `Rewrite as a SARGable half-open range on \`${col}\` instead of wrapping it in a function.`;
      push({
        rule_id: "BQ003",
        rule_name: "non-sargable-predicate",
        severity: knownLarge ? "error" : "warning",
        confidence: knownLarge ? "high" : "medium",
        line: lineNo,
        message: `Non-SARGable predicate wraps column \`${col}\` in a function, preventing partition/cluster pruning.`,
        suggestion,
        estimated_savings_per_run_usd: savingsUsd,
      });
    }
  }

  // --- BQ004: Bare CROSS JOIN (allow UNNEST / LATERAL / FLATTEN across newlines) ---
  {
    const cjRe = /\bCROSS\s+JOIN\b/gi;
    let m: RegExpExecArray | null;
    while ((m = cjRe.exec(maskedSql)) !== null) {
      const after = maskedSql.slice(m.index + m[0].length);
      if (/^\s*(?:UNNEST|LATERAL|FLATTEN|EXPLODE)\b/i.test(after)) continue;
      push({
        rule_id: "BQ004",
        rule_name: "cross-join-risk",
        severity: "error",
        confidence: "high",
        line: offsetToLine(maskedSql, m.index),
        message: "`CROSS JOIN` produces a Cartesian product that can explode compute and shuffle cost.",
        suggestion: "Replace with an explicit `INNER JOIN ... ON` condition, or suppress if intentional.",
      });
    }
  }

  // --- BQ005: ORDER BY without LIMIT inside CTE (ignores window OVER(ORDER BY) and LIMIT) ---
  for (const ob of findWastedCteOrderBys(maskedSql)) {
    push({
      rule_id: "BQ005",
      rule_name: "order-by-without-limit-in-cte",
      severity: "warning",
      confidence: "high",
      line: ob.line,
      message: "`ORDER BY` without `LIMIT` inside a CTE wastes distributed sort compute.",
      suggestion: "Remove `ORDER BY` from the CTE, add a `LIMIT`, or move it to the outermost `SELECT`.",
    });
  }

  // --- BQ006: UNION DISTINCT ---
  {
    const udRe = /\bUNION\s+DISTINCT\b/gi;
    let m: RegExpExecArray | null;
    while ((m = udRe.exec(maskedSql)) !== null) {
      push({
        rule_id: "BQ006",
        rule_name: "union-distinct-cost",
        severity: "warning",
        confidence: "high",
        line: offsetToLine(maskedSql, m.index),
        message: "`UNION DISTINCT` forces a full distributed shuffle and deduplication across all columns.",
        suggestion: "Use `UNION ALL` if branches are already disjoint, or document with `-- bqguard: ignore=BQ006`.",
      });
    }
  }

  // --- BQ007: Leading wildcard LIKE '%...' (check LIKE in maskedSql + literal in cleanSql) ---
  {
    const likeRe = /\bLIKE\b/gi;
    let m: RegExpExecArray | null;
    while ((m = likeRe.exec(maskedSql)) !== null) {
      const rawAfter = cleanSql.slice(m.index + m[0].length);
      if (/^\s+['"]%/.test(rawAfter)) {
        push({
          rule_id: "BQ007",
          rule_name: "leading-wildcard-like",
          severity: "warning",
          confidence: heaviestTable ? "high" : "medium",
          line: offsetToLine(maskedSql, m.index),
          message: "Leading wildcard `LIKE '%...'` disables prefix/cluster pruning and forces full string scanning.",
          suggestion: "Prefer exact match (`=`), prefix match (`LIKE 'prefix%'`), or a Search Index (`SEARCH(...)`).",
        });
      }
    }
  }

  // --- BQ012: Redundant SELECT DISTINCT with GROUP BY in the SAME SELECT block ---
  {
    const sdRe = /\bSELECT\s+DISTINCT\b/gi;
    let m: RegExpExecArray | null;
    while ((m = sdRe.exec(maskedSql)) !== null) {
      if (selectHasGroupByInSameBlock(maskedSql, m.index)) {
        push({
          rule_id: "BQ012",
          rule_name: "unnecessary-select-distinct",
          severity: "warning",
          confidence: "medium",
          line: offsetToLine(maskedSql, m.index),
          message: "`SELECT DISTINCT` combined with `GROUP BY` performs redundant deduplication.",
          suggestion: "Remove `DISTINCT` when `GROUP BY` already guarantees unique rows.",
        });
      }
    }
  }

  // --- BQ015: dbt hardcoded full_refresh=true (inside {{ config(...) }} Jinja) ---
  {
    const frRe = /\bfull_refresh\s*=\s*true\b/gi;
    let m: RegExpExecArray | null;
    while ((m = frRe.exec(maskedSql)) !== null) {
      push({
        rule_id: "BQ015",
        rule_name: "dbt-hardcoded-full-refresh",
        severity: "error",
        confidence: "high",
        line: offsetToLine(maskedSql, m.index),
        message: "dbt model hardcodes `full_refresh=true`, silently forcing full table rebuilds on every run.",
        suggestion: "Remove `full_refresh=true` from `{{ config(...) }}` and pass `--full-refresh` via CLI only when needed.",
      });
    }
  }

  // --- BQ002: Missing partition filter on known large partitioned table ---
  for (const tbl of largeTables) {
    if (!tbl.partitionColumn) continue;
    const whereParts = maskedSql.split(/\bWHERE\b/i).slice(1).join(" ");
    const hasPartColInWhere =
      whereParts.length > 0 && new RegExp(`\\b${tbl.partitionColumn}\\b`, "i").test(whereParts);
    if (!hasPartColInWhere) {
      const tblLine = Math.max(
        1,
        maskedLines.findIndex((ln) => ln.toLowerCase().includes(tbl.shortName)) + 1
      );
      push({
        rule_id: "BQ002",
        rule_name: "missing-partition-filter",
        severity: "error",
        confidence: "high",
        line: tblLine,
        message: `Table \`${tbl.name}\` (${tbl.sizeGb.toFixed(1)} GB) is partitioned by \`${tbl.partitionColumn}\`, but no \`WHERE\` filter on \`${tbl.partitionColumn}\` was detected.`,
        suggestion: `Add a SARGable \`WHERE ${tbl.partitionColumn} >= ...\` predicate to enable partition pruning.`,
        estimated_savings_per_run_usd: Math.round(estimateFullScanUsd(tbl.sizeGb) * 0.9 * 100) / 100,
      });
    }
  }

  return findings;
}

interface TextReplacement {
  start: number;
  end: number;
  replacement: string;
  description: string;
}

/**
 * Surgical zero-Python auto-fixer (BQ003 & BQ005) operating on exact character spans.
 * Preserves comments, indentation, CRLF/LF line endings, and semicolons; skips unsafe cases.
 */
export function fixSqlFallback(sql: string): FallbackFixResult {
  const hasBom = sql.startsWith("\uFEFF");
  const body = hasBom ? sql.slice(1) : sql;
  const maskedSql = maskSqlNonCode(body);
  const replacements: TextReplacement[] = [];

  // 1. BQ005: remove wasted CTE ORDER BY spans (preserving closing parens & indentation)
  for (const ob of findWastedCteOrderBys(maskedSql)) {
    let delStart = ob.start;
    let delEnd = ob.end;

    // Expand backwards to include leading spaces/tabs on the ORDER BY line
    let lineStart = delStart;
    while (lineStart > 0 && (body[lineStart - 1] === " " || body[lineStart - 1] === "\t")) {
      lineStart--;
    }
    const onlyWhitespaceBefore = lineStart === 0 || body[lineStart - 1] === "\n" || body[lineStart - 1] === "\r";

    // Check what follows delEnd on the same line
    let afterEnd = delEnd;
    while (afterEnd < body.length && (body[afterEnd] === " " || body[afterEnd] === "\t")) {
      afterEnd++;
    }
    const atLineEnd =
      afterEnd === body.length || body[afterEnd] === "\n" || body[afterEnd] === "\r";

    if (onlyWhitespaceBefore && atLineEnd) {
      delStart = lineStart;
      delEnd = afterEnd;
      if (body[delEnd] === "\r" && body[delEnd + 1] === "\n") delEnd += 2;
      else if (body[delEnd] === "\n") delEnd += 1;
    } else if (onlyWhitespaceBefore) {
      // Something like `)` follows on the same line — keep `)` and its newline, drop `ORDER BY ...`
      delStart = ob.start;
      delEnd = ob.end;
    }

    replacements.push({
      start: delStart,
      end: delEnd,
      replacement: "",
      description: `Removed wasted CTE ORDER BY on line ${ob.line} (BQ005)`,
    });
  }

  // 2. BQ003: EXTRACT(YEAR FROM col) = YYYY  or  YEAR(col) = YYYY (only inside WHERE/ON/HAVING)
  {
    const extractRe =
      /(?:\bEXTRACT\s*\(\s*YEAR\s+FROM\s+([A-Za-z0-9_.]+)\s*\)|\bYEAR\s*\(\s*([A-Za-z0-9_.]+)\s*\))\s*=\s*(\d{4})\b/gi;
    let m: RegExpExecArray | null;
    while ((m = extractRe.exec(maskedSql)) !== null) {
      if (!isInFilterClause(maskedSql, m.index)) continue;
      const col = m[1] || m[2];
      const yr = m[3];
      const nextYr = parseInt(yr, 10) + 1;
      const before = maskedSql.slice(Math.max(0, m.index - 20), m.index);
      const precededByNot = /\bNOT\s+$/.test(before);
      const expr = `${col} >= '${yr}-01-01' AND ${col} < '${nextYr}-01-01'`;
      replacements.push({
        start: m.index,
        end: m.index + m[0].length,
        replacement: precededByNot ? `(${expr})` : expr,
        description: `Rewrote non-SARGable year filter on ${col} to half-open range (BQ003)`,
      });
    }
  }

  // 3. BQ003: DATE(col) = 'YYYY-MM-DD' / TO_DATE(col) = 'YYYY-MM-DD' (skip timezone-shifted DATE(col, 'tz')!)
  {
    const dateRe = /\b(?:DATE|TO_DATE)\s*\(\s*([A-Za-z0-9_.]+)\s*\)\s*=/gi;
    let m: RegExpExecArray | null;
    while ((m = dateRe.exec(maskedSql)) !== null) {
      if (!isInFilterClause(maskedSql, m.index)) continue;
      const rawAfter = body.slice(m.index + m[0].length);
      const litMatch = rawAfter.match(/^(\s*)(['"])(\d{4}-\d{2}-\d{2})\2/);
      if (!litMatch) continue;
      // Guard against `DATE(col) = '...' AS alias` just in case
      const afterLit = maskedSql.slice(m.index + m[0].length + litMatch[0].length);
      if (/^\s+AS\b/i.test(afterLit)) continue;

      const col = m[1];
      const dt = litMatch[3];
      const d = new Date(`${dt}T00:00:00Z`);
      if (Number.isNaN(d.getTime())) continue;
      d.setUTCDate(d.getUTCDate() + 1);
      const nextDt = d.toISOString().slice(0, 10);

      const before = maskedSql.slice(Math.max(0, m.index - 20), m.index);
      const precededByNot = /\bNOT\s+$/.test(before);
      const expr = `${col} >= '${dt}' AND ${col} < '${nextDt}'`;
      replacements.push({
        start: m.index,
        end: m.index + m[0].length + litMatch[0].length,
        replacement: precededByNot ? `(${expr})` : expr,
        description: `Rewrote DATE(${col}) = '${dt}' to half-open range (BQ003)`,
      });
    }
  }

  if (replacements.length === 0) {
    return { changed: false, fixedSql: sql, changes: [] };
  }

  // Apply non-overlapping replacements from end to start so earlier offsets stay valid
  replacements.sort((a, b) => b.start - a.start);
  let fixed = body;
  const appliedChanges: string[] = [];
  let lastStart = Number.POSITIVE_INFINITY;

  for (const r of replacements) {
    if (r.end > lastStart) continue;
    fixed = fixed.slice(0, r.start) + r.replacement + fixed.slice(r.end);
    appliedChanges.unshift(r.description);
    lastStart = r.start;
  }

  const finalSql = hasBom ? `\uFEFF${fixed}` : fixed;
  return {
    changed: finalSql !== sql,
    fixedSql: finalSql,
    changes: appliedChanges,
  };
}
