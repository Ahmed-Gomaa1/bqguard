/**
 * Zero-Python built-in SQL FinOps analyzer & surgical auto-fixer for instant VS Code diagnostics.
 *
 * Used automatically whenever the full Python `bqguard` CLI is not installed yet,
 * so the extension works out-of-the-box in < 2ms with zero setup.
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

  const ignoreRe = /(?:--|\/\*)\s*bqguard\s*:\s*ignore(?:-file)?(?:=([A-Za-z0-9_]+(?:\s*,\s*[A-Za-z0-9_]+)*))?/i;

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

function findReferencedTables(sql: string, meta: Map<string, TableMetaLite>): TableMetaLite[] {
  const found: TableMetaLite[] = [];
  const seen = new Set<string>();
  const re = /\b(?:FROM|JOIN)\s+[`"']?([A-Za-z0-9_.-]+)[`"']?/gi;
  let m: RegExpExecArray | null;
  while ((m = re.exec(sql)) !== null) {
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

/** Run lightweight zero-Python FinOps analysis directly in TypeScript. */
export function analyzeSqlFallback(
  sql: string,
  metadataYaml = "",
  minTableSizeGb = 1.0
): FallbackFinding[] {
  const cleanSql = sql.replace(/^\uFEFF/, "");
  if (!cleanSql.trim()) return [];

  const lines = cleanSql.split(/\r?\n/);
  const ignores = extractInlineIgnores(lines);
  const meta = parseMetadataYamlLite(metadataYaml);
  const tables = findReferencedTables(cleanSql, meta);
  const largeTables = tables.filter((t) => t.sizeGb >= minTableSizeGb);
  const allSmallKnown = tables.length > 0 && largeTables.length === 0;
  const heaviestTable = largeTables.sort((a, b) => b.sizeGb - a.sizeGb)[0];

  const findings: FallbackFinding[] = [];
  const push = (f: FallbackFinding): void => {
    if (!isIgnored(ignores, f.rule_id, f.line)) {
      findings.push(f);
    }
  };

  let inCte = false;
  let cteDepth = 0;

  for (let i = 0; i < lines.length; i++) {
    const lineNo = i + 1;
    const raw = lines[i];
    const codeOnly = raw.replace(/--.*$/, "");
    const upper = codeOnly.toUpperCase();

    if (/\bWITH\b/.test(upper)) inCte = true;
    if (inCte) {
      for (const ch of codeOnly) {
        if (ch === "(") cteDepth++;
        else if (ch === ")") cteDepth = Math.max(0, cteDepth - 1);
      }
    }

    // BQ001: SELECT * (ignore COUNT(*), small known tables)
    if (
      !allSmallKnown &&
      /\bSELECT\b/.test(upper) &&
      /(?:SELECT\s+(?:DISTINCT\s+)?(?:[A-Za-z0-9_]+\.)?\*(?!\s*\))|^\s*(?:[A-Za-z0-9_]+\.)?\*\s*,?)/i.test(
        codeOnly
      ) &&
      !/COUNT\s*\(\s*\*\s*\)/i.test(codeOnly)
    ) {
      const knownLarge = Boolean(heaviestTable);
      const beforeUsd = heaviestTable ? estimateFullScanUsd(heaviestTable.sizeGb) : null;
      const savingsUsd = beforeUsd ? Math.round(beforeUsd * 0.5 * 100) / 100 : null;
      push({
        rule_id: "BQ001",
        rule_name: "no-select-star",
        severity: knownLarge ? "error" : "warning",
        confidence: knownLarge ? "high" : "medium",
        line: lineNo,
        message: heaviestTable
          ? `\`SELECT *\` reads every column from \`${heaviestTable.name}\` (${heaviestTable.sizeGb.toFixed(1)} GB), inflating bytes billed.`
          : "`SELECT *` reads every column from a columnar table (size unknown — add metadata.yaml for size-aware filtering).",
        suggestion: "Explicitly list only the columns required by downstream consumers.",
        estimated_savings_per_run_usd: savingsUsd,
      });
    } else if (
      !allSmallKnown &&
      /^\s*(?:[A-Za-z0-9_]+\.)?\*\s*,?\s*$/.test(codeOnly) &&
      i > 0 &&
      /\bSELECT\b/i.test(lines[i - 1])
    ) {
      const knownLarge = Boolean(heaviestTable);
      const beforeUsd = heaviestTable ? estimateFullScanUsd(heaviestTable.sizeGb) : null;
      const savingsUsd = beforeUsd ? Math.round(beforeUsd * 0.5 * 100) / 100 : null;
      push({
        rule_id: "BQ001",
        rule_name: "no-select-star",
        severity: knownLarge ? "error" : "warning",
        confidence: knownLarge ? "high" : "medium",
        line: lineNo - 1,
        message: heaviestTable
          ? `\`SELECT *\` reads every column from \`${heaviestTable.name}\` (${heaviestTable.sizeGb.toFixed(1)} GB), inflating bytes billed.`
          : "`SELECT *` reads every column from a columnar table (size unknown — add metadata.yaml for size-aware filtering).",
        suggestion: "Explicitly list only the columns required by downstream consumers.",
        estimated_savings_per_run_usd: savingsUsd,
      });
    }

    // BQ003: Non-SARGable predicate wrapping date/timestamp column
    const extractMatch = codeOnly.match(
      /EXTRACT\s*\(\s*YEAR\s+FROM\s+([A-Za-z0-9_.]+)\s*\)\s*=\s*(\d{4})/i
    );
    const dateFnMatch = codeOnly.match(
      /\b(?:DATE|TO_DATE)\s*\(\s*([A-Za-z0-9_.]+)(?:\s*,\s*['"][^'"]+['"])?\s*\)\s*=\s*['"](\d{4}-\d{2}-\d{2})['"]/i
    );
    const yearFnMatch = codeOnly.match(
      /\bYEAR\s*\(\s*([A-Za-z0-9_.]+)\s*\)\s*=\s*(\d{4})/i
    );

    if (extractMatch || dateFnMatch || yearFnMatch) {
      const col = (extractMatch?.[1] || dateFnMatch?.[1] || yearFnMatch?.[1] || "").trim();
      const knownLarge = Boolean(heaviestTable);
      const beforeUsd = heaviestTable ? estimateFullScanUsd(heaviestTable.sizeGb) : null;
      const savingsUsd = beforeUsd ? Math.round(beforeUsd * 0.96 * 100) / 100 : null;
      const year = extractMatch?.[2] || yearFnMatch?.[2];
      const nextYear = year ? String(parseInt(year, 10) + 1) : "";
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

    // BQ004: Bare CROSS JOIN (allow UNNEST / LATERAL FLATTEN / LATERAL VIEW)
    if (
      /\bCROSS\s+JOIN\b/i.test(codeOnly) &&
      !/\b(?:UNNEST|FLATTEN|LATERAL)\b/i.test(codeOnly)
    ) {
      push({
        rule_id: "BQ004",
        rule_name: "cross-join-risk",
        severity: "error",
        confidence: "high",
        line: lineNo,
        message: "`CROSS JOIN` produces a Cartesian product that can explode compute and shuffle cost.",
        suggestion: "Replace with an explicit `INNER JOIN ... ON` condition, or suppress if intentional.",
      });
    }

    // BQ005: ORDER BY without LIMIT inside CTE
    if (
      inCte &&
      cteDepth > 0 &&
      /^\s*ORDER\s+BY\b/i.test(codeOnly) &&
      !/\bLIMIT\b/i.test(codeOnly) &&
      !/\bOVER\s*\(/i.test(codeOnly) &&
      !(i + 1 < lines.length && /\bLIMIT\b/i.test(lines[i + 1]))
    ) {
      push({
        rule_id: "BQ005",
        rule_name: "order-by-without-limit-in-cte",
        severity: "warning",
        confidence: "high",
        line: lineNo,
        message: "`ORDER BY` without `LIMIT` inside a CTE wastes distributed sort compute.",
        suggestion: "Remove `ORDER BY` from the CTE, add a `LIMIT`, or move it to the outermost `SELECT`.",
      });
    }

    // BQ006: UNION DISTINCT
    if (/\bUNION\s+DISTINCT\b/i.test(codeOnly)) {
      push({
        rule_id: "BQ006",
        rule_name: "union-distinct-cost",
        severity: "warning",
        confidence: "high",
        line: lineNo,
        message: "`UNION DISTINCT` forces a full distributed shuffle and deduplication across all columns.",
        suggestion: "Use `UNION ALL` if branches are already disjoint, or document with `-- bqguard: ignore=BQ006`.",
      });
    }

    // BQ007: Leading wildcard LIKE '%...'
    if (/\bLIKE\s+['"]%/i.test(codeOnly)) {
      push({
        rule_id: "BQ007",
        rule_name: "leading-wildcard-like",
        severity: "warning",
        confidence: heaviestTable ? "high" : "medium",
        line: lineNo,
        message: "Leading wildcard `LIKE '%...'` disables prefix/cluster pruning and forces full string scanning.",
        suggestion: "Prefer exact match (`=`), prefix match (`LIKE 'prefix%'`), or a Search Index (`SEARCH(...)`).",
      });
    }

    // BQ012: Redundant SELECT DISTINCT with GROUP BY
    if (/\bSELECT\s+DISTINCT\b/i.test(codeOnly) && /\bGROUP\s+BY\b/i.test(cleanSql)) {
      push({
        rule_id: "BQ012",
        rule_name: "unnecessary-select-distinct",
        severity: "warning",
        confidence: "medium",
        line: lineNo,
        message: "`SELECT DISTINCT` combined with `GROUP BY` performs redundant deduplication.",
        suggestion: "Remove `DISTINCT` when `GROUP BY` already guarantees unique rows.",
      });
    }

    // BQ015: dbt hardcoded full_refresh=true
    if (/full_refresh\s*=\s*true/i.test(codeOnly)) {
      push({
        rule_id: "BQ015",
        rule_name: "dbt-hardcoded-full-refresh",
        severity: "error",
        confidence: "high",
        line: lineNo,
        message: "dbt model hardcodes `full_refresh=true`, silently forcing full table rebuilds on every run.",
        suggestion: "Remove `full_refresh=true` from `{{ config(...) }}` and pass `--full-refresh` via CLI only when needed.",
      });
    }
  }

  // BQ002: Missing partition filter on known large partitioned table
  for (const tbl of largeTables) {
    if (!tbl.partitionColumn) continue;
    const hasWhere = /\bWHERE\b/i.test(cleanSql);
    const hasPartColInWhere =
      hasWhere && new RegExp(`\\b${tbl.partitionColumn}\\b`, "i").test(cleanSql.split(/\bWHERE\b/i).slice(1).join(" "));
    if (!hasPartColInWhere) {
      const tblLine = Math.max(
        1,
        lines.findIndex((ln) => ln.toLowerCase().includes(tbl.shortName)) + 1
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

/** Surgical zero-Python auto-fixer (BQ003 & BQ005) preserving comments, indentation, and semicolons. */
export function fixSqlFallback(sql: string): FallbackFixResult {
  const lines = sql.split(/\r?\n/);
  const out: string[] = [];
  const changes: string[] = [];
  let inCte = false;
  let cteDepth = 0;

  for (let i = 0; i < lines.length; i++) {
    let line = lines[i];
    const codeOnly = line.replace(/--.*$/, "");
    const upper = codeOnly.toUpperCase();

    if (/\bWITH\b/.test(upper)) inCte = true;
    if (inCte) {
      for (const ch of codeOnly) {
        if (ch === "(") cteDepth++;
        else if (ch === ")") cteDepth = Math.max(0, cteDepth - 1);
      }
    }

    // BQ005: drop wasted ORDER BY inside CTE without LIMIT
    if (
      inCte &&
      cteDepth > 0 &&
      /^\s*ORDER\s+BY\b/i.test(codeOnly) &&
      !/\bLIMIT\b/i.test(codeOnly) &&
      !/\bOVER\s*\(/i.test(codeOnly) &&
      !(i + 1 < lines.length && /\bLIMIT\b/i.test(lines[i + 1]))
    ) {
      changes.push(`Removed wasted CTE ORDER BY on line ${i + 1} (BQ005)`);
      continue;
    }

    // BQ003: EXTRACT(YEAR FROM col) = YYYY  or  YEAR(col) = YYYY
    const extractRe = /(?:EXTRACT\s*\(\s*YEAR\s+FROM\s+([A-Za-z0-9_.]+)\s*\)|YEAR\s*\(\s*([A-Za-z0-9_.]+)\s*\))\s*=\s*(\d{4})/i;
    if (extractRe.test(codeOnly)) {
      line = line.replace(extractRe, (_m, c1, c2, yr) => {
        const col = c1 || c2;
        const nextYr = parseInt(yr, 10) + 1;
        changes.push(`Rewrote non-SARGable year filter on ${col} to half-open range (BQ003)`);
        return `${col} >= '${yr}-01-01' AND ${col} < '${nextYr}-01-01'`;
      });
    } else {
      // BQ003: DATE(col) = 'YYYY-MM-DD' (skip timezone-shifted DATE(col, 'tz')!)
      const dateRe = /\b(?:DATE|TO_DATE)\s*\(\s*([A-Za-z0-9_.]+)\s*\)\s*=\s*['"](\d{4}-\d{2}-\d{2})['"]/i;
      if (dateRe.test(codeOnly)) {
        line = line.replace(dateRe, (_m, col, dt) => {
          const d = new Date(`${dt}T00:00:00Z`);
          d.setUTCDate(d.getUTCDate() + 1);
          const nextDt = d.toISOString().slice(0, 10);
          changes.push(`Rewrote DATE(${col}) = '${dt}' to half-open range (BQ003)`);
          return `${col} >= '${dt}' AND ${col} < '${nextDt}'`;
        });
      }
    }

    out.push(line);
  }

  return {
    changed: changes.length > 0,
    fixedSql: out.join("\n"),
    changes,
  };
}
