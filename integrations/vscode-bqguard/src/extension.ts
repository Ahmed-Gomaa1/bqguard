import { execFile } from "node:child_process";
import * as path from "node:path";
import * as vscode from "vscode";

interface BqGuardFinding {
  rule_id: string;
  rule_name: string;
  severity: "error" | "warning" | "info";
  confidence?: string;
  line?: number;
  message: string;
  suggestion: string;
  estimated_savings_per_run_usd?: number | null;
}

interface BqGuardJsonOutput {
  reports?: Array<{
    parse_error?: string | null;
    findings?: BqGuardFinding[];
  }>;
}

const AUTO_FIXABLE_RULES = new Set(["BQ003", "BQ005"]);
const DOCS_BASE = "https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules";

let diagnosticCollection: vscode.DiagnosticCollection;
let statusBarItem: vscode.StatusBarItem;
let warnedMissingCli = false;
let resolvedCommand: { bin: string; prefix: string[] } | null = null;

function getConfig() {
  const cfg = vscode.workspace.getConfiguration("bqguard");
  return {
    executable: cfg.get<string>("executablePath", "bqguard").trim() || "bqguard",
    dialect: cfg.get<string>("dialect", "bigquery"),
    metadataPath: cfg.get<string>("metadataPath", "").trim(),
    checkOnSave: cfg.get<boolean>("checkOnSave", true),
  };
}

function getCandidateCommands(executable: string): Array<{ bin: string; prefix: string[] }> {
  if (executable !== "bqguard") {
    return [{ bin: executable, prefix: [] }];
  }
  if (resolvedCommand) {
    return [resolvedCommand];
  }
  return [
    { bin: "bqguard", prefix: [] },
    { bin: "python", prefix: ["-m", "bqguard"] },
    { bin: "python3", prefix: ["-m", "bqguard"] },
    { bin: "py", prefix: ["-m", "bqguard"] },
  ];
}

function execBqGuard(
  subArgs: string[],
  cwd: string,
  executable: string,
  callback: (err: NodeJS.ErrnoException | null, stdout: string) => void
): void {
  const candidates = getCandidateCommands(executable);

  const tryNext = (idx: number): void => {
    const candidate = candidates[idx];
    execFile(
      candidate.bin,
      [...candidate.prefix, ...subArgs],
      { cwd, timeout: 15_000 },
      (err, stdout, stderr) => {
        const errCode = (err as NodeJS.ErrnoException | null)?.code;
        const missingModule =
          typeof stderr === "string" &&
          (stderr.includes("No module named bqguard") || stderr.includes("was not found"));
        if ((errCode === "ENOENT" || missingModule) && idx + 1 < candidates.length) {
          tryNext(idx + 1);
          return;
        }
        if (errCode !== "ENOENT" && !missingModule && executable === "bqguard") {
          resolvedCommand = candidate;
        }
        callback(err as NodeJS.ErrnoException | null, stdout ?? "");
      }
    );
  };

  tryNext(0);
}

function isSqlDocument(doc: vscode.TextDocument): boolean {
  return (
    doc.uri.scheme === "file" &&
    (doc.languageId === "sql" ||
      doc.languageId === "jinja-sql" ||
      doc.fileName.toLowerCase().endsWith(".sql"))
  );
}

function toSeverity(sev: string): vscode.DiagnosticSeverity {
  if (sev === "error") return vscode.DiagnosticSeverity.Error;
  if (sev === "warning") return vscode.DiagnosticSeverity.Warning;
  return vscode.DiagnosticSeverity.Information;
}

function runCheckOnDocument(doc: vscode.TextDocument): void {
  if (!isSqlDocument(doc)) return;

  const cfg = getConfig();
  const cwd =
    vscode.workspace.getWorkspaceFolder(doc.uri)?.uri.fsPath ??
    path.dirname(doc.fileName);

  const args = ["check", doc.fileName, "--dialect", cfg.dialect, "--format", "json"];
  if (cfg.metadataPath) {
    args.push("--metadata", cfg.metadataPath);
  }

  execBqGuard(args, cwd, cfg.executable, (err, stdout) => {
    const errCode = err?.code;
    if (errCode === "ENOENT") {
      if (!warnedMissingCli) {
        warnedMissingCli = true;
        vscode.window.showWarningMessage(
          "bqguard CLI not found on PATH. Install it with `pip install bqguard` or set `bqguard.executablePath`."
        );
      }
      return;
    }

    if (!stdout || !stdout.trim()) return;

    let parsed: BqGuardJsonOutput;
    try {
      parsed = JSON.parse(stdout) as BqGuardJsonOutput;
    } catch {
      return;
    }

    const report = parsed.reports?.[0];
    const diagnostics: vscode.Diagnostic[] = [];

    if (report?.parse_error) {
      const range = new vscode.Range(0, 0, 0, Math.max(1, doc.lineAt(0).text.length));
      const diag = new vscode.Diagnostic(
        range,
        `bqguard parse error: ${report.parse_error}`,
        vscode.DiagnosticSeverity.Error
      );
      diag.source = "bqguard";
      diagnostics.push(diag);
    }

    for (const f of report?.findings ?? []) {
      const lineIdx = Math.max(0, Math.min((f.line ?? 1) - 1, doc.lineCount - 1));
      const lineText = doc.lineAt(lineIdx).text;
      const startCol = Math.max(0, lineText.search(/\S/));
      const endCol = Math.max(startCol + 1, lineText.length);
      const range = new vscode.Range(lineIdx, startCol, lineIdx, endCol);

      const savingsNote =
        typeof f.estimated_savings_per_run_usd === "number" &&
        f.estimated_savings_per_run_usd > 0
          ? ` (est. savings ~$${f.estimated_savings_per_run_usd.toFixed(2)}/run)`
          : "";

      const diag = new vscode.Diagnostic(
        range,
        `${f.message}${savingsNote}\nFix: ${f.suggestion}`,
        toSeverity(f.severity)
      );
      diag.source = "bqguard";
      diag.code = {
        value: f.rule_id,
        target: vscode.Uri.parse(`${DOCS_BASE}/${f.rule_id}.md`),
      };
      diagnostics.push(diag);
    }

    diagnosticCollection.set(doc.uri, diagnostics);

    const errors = diagnostics.filter((d) => d.severity === vscode.DiagnosticSeverity.Error).length;
    const warnings = diagnostics.filter((d) => d.severity === vscode.DiagnosticSeverity.Warning).length;
    if (errors === 0 && warnings === 0) {
      statusBarItem.text = "$(shield) bqguard: OK";
    } else {
      statusBarItem.text = `$(shield) bqguard: ${errors}E / ${warnings}W`;
    }
    statusBarItem.show();
  });
}

function runAutoFixOnActiveEditor(): void {
  const editor = vscode.window.activeTextEditor;
  if (!editor || !isSqlDocument(editor.document)) {
    vscode.window.showInformationMessage("Open a .sql file to run bqguard auto-fix.");
    return;
  }

  const doc = editor.document;
  const cfg = getConfig();
  const cwd =
    vscode.workspace.getWorkspaceFolder(doc.uri)?.uri.fsPath ??
    path.dirname(doc.fileName);

  const args = ["check", doc.fileName, "--dialect", cfg.dialect, "--fix"];
  if (cfg.metadataPath) {
    args.push("--metadata", cfg.metadataPath);
  }

  doc.save().then(() => {
    execBqGuard(args, cwd, cfg.executable, (err) => {
      const errCode = err?.code;
      if (errCode === "ENOENT") {
        vscode.window.showErrorMessage("bqguard CLI not found. Run `pip install bqguard`.");
        return;
      }
      runCheckOnDocument(doc);
      vscode.window.showInformationMessage("bqguard surgical auto-fix applied (BQ003/BQ005).");
    });
  });
}

class BqGuardQuickFixProvider implements vscode.CodeActionProvider {
  public static readonly providedCodeActionKinds = [vscode.CodeActionKind.QuickFix];

  provideCodeActions(
    _document: vscode.TextDocument,
    _range: vscode.Range,
    context: vscode.CodeActionContext
  ): vscode.CodeAction[] {
    const actions: vscode.CodeAction[] = [];
    for (const diag of context.diagnostics) {
      if (diag.source !== "bqguard") continue;
      const ruleId = typeof diag.code === "object" ? String(diag.code.value) : String(diag.code ?? "");
      if (AUTO_FIXABLE_RULES.has(ruleId)) {
        const action = new vscode.CodeAction(
          `bqguard: Apply surgical auto-fix (${ruleId})`,
          vscode.CodeActionKind.QuickFix
        );
        action.command = {
          command: "bqguard.fixFile",
          title: "bqguard: Apply Safe Auto-Fix",
        };
        action.diagnostics = [diag];
        action.isPreferred = true;
        actions.push(action);
      }
    }
    return actions;
  }
}

export function activate(context: vscode.ExtensionContext): void {
  diagnosticCollection = vscode.languages.createDiagnosticCollection("bqguard");
  statusBarItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBarItem.command = "bqguard.checkFile";
  statusBarItem.tooltip = "Click to run bqguard FinOps check on current SQL file";

  context.subscriptions.push(
    diagnosticCollection,
    statusBarItem,
    vscode.commands.registerCommand("bqguard.checkFile", () => {
      const doc = vscode.window.activeTextEditor?.document;
      if (doc) runCheckOnDocument(doc);
    }),
    vscode.commands.registerCommand("bqguard.fixFile", runAutoFixOnActiveEditor),
    vscode.commands.registerCommand("bqguard.openPlayground", () => {
      vscode.env.openExternal(vscode.Uri.parse("https://bqguard.pages.dev"));
    }),
    vscode.languages.registerCodeActionsProvider(
      [{ language: "sql" }, { language: "jinja-sql" }],
      new BqGuardQuickFixProvider(),
      { providedCodeActionKinds: BqGuardQuickFixProvider.providedCodeActionKinds }
    ),
    vscode.workspace.onDidOpenTextDocument(runCheckOnDocument),
    vscode.workspace.onDidSaveTextDocument((doc) => {
      if (getConfig().checkOnSave) runCheckOnDocument(doc);
    }),
    vscode.workspace.onDidCloseTextDocument((doc) => {
      diagnosticCollection.delete(doc.uri);
    })
  );

  if (vscode.window.activeTextEditor) {
    runCheckOnDocument(vscode.window.activeTextEditor.document);
  }
}

export function deactivate(): void {
  diagnosticCollection?.dispose();
  statusBarItem?.dispose();
}
