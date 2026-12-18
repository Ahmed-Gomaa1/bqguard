/**
 * bqguard — Offline SQL & dbt FinOps Guard Mod for Claude Code
 *
 * Runs `bqguard` completely offline (zero warehouse credentials, zero scan cost):
 *  1. Guards `dbt run` / `dbt build` / `bq query` commands when changed SQL has ERROR findings.
 *  2. Inspects `.sql` files after Edit/Write tool calls and reports findings + cost savings.
 *
 * Requires: `pip install bqguard` (https://github.com/Ahmed-Gomaa1/bqguard)
 */

import { execFileSync } from "node:child_process";

interface BqGuardFinding {
  rule_id: string;
  severity: "error" | "warning" | "info";
  confidence?: string;
  line?: number;
  source_path?: string;
  message: string;
  estimated_savings_per_run_usd?: number | null;
}

interface BqGuardReport {
  reports?: Array<{
    findings?: BqGuardFinding[];
  }>;
  findings?: BqGuardFinding[];
}

interface ToolCallEvent {
  tool?: string;
  args?: Record<string, unknown>;
}

interface ModEngine {
  ui?: {
    toast?: (message: string, level?: "info" | "warn" | "error") => void;
    statusLine?: (text: string) => void;
  };
  cwd?: string;
}

type MiddlewareFn = (
  $: ModEngine,
  event: ToolCallEvent,
  next: (event: ToolCallEvent) => unknown
) => unknown;

type RegisterOn = (hook: string, handler: MiddlewareFn) => void;

const WAREHOUSE_EXEC_RE = /\b(dbt\s+(run|build)|bq\s+query)\b/i;
let warnedMissingCli = false;

function runBqGuard(args: string[], $: ModEngine): BqGuardReport | null {
  const bin = process.env.BQGUARD_BIN || "bqguard";
  const prefix = process.env.BQGUARD_PREFIX_ARGS
    ? process.env.BQGUARD_PREFIX_ARGS.split(" ").filter(Boolean)
    : [];
  try {
    const out = execFileSync(bin, [...prefix, "check", ...args, "--format", "json"], {
      cwd: $.cwd,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
      timeout: 15_000,
    });
    return JSON.parse(out) as BqGuardReport;
  } catch (err: unknown) {
    // bqguard exits with code 1 when error-level findings exist, still emitting valid JSON to stdout.
    const execErr = err as { stdout?: string; code?: string };
    if (execErr?.code === "ENOENT") {
      if (!warnedMissingCli) {
        warnedMissingCli = true;
        $.ui?.toast?.("bqguard CLI not found on PATH — run `pip install bqguard`", "warn");
      }
      return null;
    }
    if (execErr?.stdout) {
      try {
        return JSON.parse(execErr.stdout) as BqGuardReport;
      } catch {
        return null;
      }
    }
    return null;
  }
}

function collectFindings(report: BqGuardReport | null): BqGuardFinding[] {
  if (!report) return [];
  if (Array.isArray(report.reports)) {
    return report.reports.flatMap((r) => r.findings ?? []);
  }
  return report.findings ?? [];
}

function formatSummary(findings: BqGuardFinding[]): string {
  const top = findings.slice(0, 5).map((f) => {
    const loc = f.line ? `L${f.line}` : "";
    const save =
      typeof f.estimated_savings_per_run_usd === "number" &&
      f.estimated_savings_per_run_usd > 0
        ? ` (~$${f.estimated_savings_per_run_usd.toFixed(2)}/run)`
        : "";
    return `- [${f.severity.toUpperCase()}] ${f.rule_id} ${loc}: ${f.message}${save}`;
  });
  const extra = findings.length > 5 ? `\n...and ${findings.length - 5} more finding(s).` : "";
  return `${top.join("\n")}${extra}`;
}

function extractSqlPath(args?: Record<string, unknown>): string | null {
  if (!args) return null;
  const candidate = args.file_path ?? args.path ?? args.target_file;
  if (typeof candidate === "string" && candidate.toLowerCase().endsWith(".sql")) {
    return candidate;
  }
  return null;
}

export function register(on: RegisterOn): void {
  on("tool.call", ($: ModEngine, event: ToolCallEvent, next) => {
    const toolName = (event.tool ?? "").toLowerCase();

    // 1. Pre-execution guard before `dbt run`, `dbt build`, or `bq query`
    if (toolName === "bash" || toolName === "shell") {
      const cmd = typeof event.args?.command === "string" ? event.args.command : "";
      if (WAREHOUSE_EXEC_RE.test(cmd)) {
        const report = runBqGuard(["--changed-only"], $);
        const errors = collectFindings(report).filter((f) => f.severity === "error");
        if (errors.length > 0) {
          const summary = formatSummary(errors);
          $.ui?.toast?.(`bqguard blocked costly SQL (${errors.length} error(s))`, "error");
          return {
            deny: true,
            reason:
              `bqguard (offline) found ${errors.length} high-cost SQL error(s) before warehouse execution:\n` +
              `${summary}\n\n` +
              `Fix the SQL (or run \`bqguard check --changed-only --fix\`) before running \`${cmd.trim()}\`.`,
          };
        }
      }
      return next(event);
    }

    // 2. Post-edit offline check whenever Claude writes or edits a `.sql` file
    const result = next(event);
    if (toolName === "edit" || toolName === "write" || toolName === "multiedit") {
      const sqlPath = extractSqlPath(event.args);
      if (sqlPath) {
        const report = runBqGuard([sqlPath], $);
        const findings = collectFindings(report);
        if (findings.length > 0) {
          const errors = findings.filter((f) => f.severity === "error").length;
          const warnings = findings.filter((f) => f.severity === "warning").length;
          $.ui?.statusLine?.(`bqguard: ${errors} error(s), ${warnings} warning(s) in ${sqlPath}`);
          $.ui?.toast?.(
            `bqguard flagged ${sqlPath} (${errors}E/${warnings}W) — run \`bqguard check ${sqlPath} --fix-dry-run\``,
            errors > 0 ? "error" : "warn"
          );
        }
      }
    }
    return result;
  });
}
