import { execFile } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as vscode from "vscode";
import { analyzeSqlFallback, fixSqlFallback } from "./fallbackEngine";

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
let outputChannel: vscode.OutputChannel;
let globalStoragePath = "";
let promptedAutoInstall = false;
let usingFallbackEngine = false;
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

function getManagedVenvDir(): string {
  return path.join(globalStoragePath, "venv");
}

function getManagedBqGuardPath(): string {
  const venvDir = getManagedVenvDir();
  return process.platform === "win32"
    ? path.join(venvDir, "Scripts", "bqguard.exe")
    : path.join(venvDir, "bin", "bqguard");
}

function getManagedPythonPath(): string {
  const venvDir = getManagedVenvDir();
  return process.platform === "win32"
    ? path.join(venvDir, "Scripts", "python.exe")
    : path.join(venvDir, "bin", "python");
}

function discoverInstalledBqGuardPaths(cwd: string): string[] {
  const found: string[] = [];
  const addIfExists = (p: string): void => {
    try {
      if (p && fs.existsSync(p) && !found.includes(p)) found.push(p);
    } catch {
      // ignore permission errors
    }
  };

  // Prefer extension-managed isolated venv if present
  if (globalStoragePath) {
    addIfExists(getManagedBqGuardPath());
  }

  if (process.platform === "win32") {
    addIfExists(path.join(cwd, ".venv", "Scripts", "bqguard.exe"));
    addIfExists(path.join(cwd, "venv", "Scripts", "bqguard.exe"));

    const roots = [
      process.env.LOCALAPPDATA ? path.join(process.env.LOCALAPPDATA, "Python") : "",
      process.env.LOCALAPPDATA ? path.join(process.env.LOCALAPPDATA, "Programs", "Python") : "",
      process.env.APPDATA ? path.join(process.env.APPDATA, "Python") : "",
    ].filter(Boolean);

    for (const root of roots) {
      try {
        if (!fs.existsSync(root)) continue;
        for (const entry of fs.readdirSync(root)) {
          addIfExists(path.join(root, entry, "Scripts", "bqguard.exe"));
        }
      } catch {
        // ignore unreadable folders
      }
    }
  } else {
    addIfExists(path.join(cwd, ".venv", "bin", "bqguard"));
    addIfExists(path.join(cwd, "venv", "bin", "bqguard"));
    addIfExists(path.join(os.homedir(), ".local", "bin", "bqguard"));
    addIfExists("/opt/homebrew/bin/bqguard");
    addIfExists("/usr/local/bin/bqguard");
  }

  return found;
}

function discoverPythonCandidates(): string[] {
  const found: string[] = [];
  const add = (p: string): void => {
    if (p && !found.includes(p)) found.push(p);
  };

  if (process.platform === "win32") {
    const roots = [
      process.env.LOCALAPPDATA ? path.join(process.env.LOCALAPPDATA, "Python") : "",
      process.env.LOCALAPPDATA ? path.join(process.env.LOCALAPPDATA, "Programs", "Python") : "",
    ].filter(Boolean);
    for (const root of roots) {
      try {
        if (!fs.existsSync(root)) continue;
        for (const entry of fs.readdirSync(root)) {
          const py = path.join(root, entry, "python.exe");
          if (fs.existsSync(py)) add(py);
        }
      } catch {
        // ignore
      }
    }
    add("python");
    add("py");
  } else {
    add("python3");
    add("python");
    add("/opt/homebrew/bin/python3");
    add("/usr/local/bin/python3");
  }
  return found;
}

function execAsync(bin: string, args: string[], timeoutMs = 120_000): Promise<{ stdout: string; stderr: string }> {
  return new Promise((resolve, reject) => {
    execFile(bin, args, { timeout: timeoutMs }, (err, stdout, stderr) => {
      if (err) {
        reject(new Error(`${err.message}\n${stderr || ""}`.trim()));
      } else {
        resolve({ stdout: stdout ?? "", stderr: stderr ?? "" });
      }
    });
  });
}

async function findWorkingPython(): Promise<string | null> {
  for (const py of discoverPythonCandidates()) {
    try {
      const res = await execAsync(py, ["-c", "import sys, venv; print(sys.executable)"], 8_000);
      if (res.stdout.trim()) return py;
    } catch {
      // try next candidate
    }
  }
  return null;
}

async function installManagedEngine(): Promise<void> {
  if (!globalStoragePath) {
    vscode.window.showErrorMessage("Extension storage path unavailable. Run `pip install bqguard` manually.");
    return;
  }

  await vscode.window.withProgress(
    {
      location: vscode.ProgressLocation.Notification,
      title: "bqguard: Installing full Python AST engine...",
      cancellable: false,
    },
    async (progress) => {
      progress.report({ message: "Locating Python 3.10+..." });
      const pyBin = await findWorkingPython();
      if (!pyBin) {
        vscode.window.showErrorMessage(
          "Python 3.10+ with `venv` was not found. Continuing with built-in Instant Zero-Python engine."
        );
        return;
      }

      try {
        fs.mkdirSync(globalStoragePath, { recursive: true });
        const venvDir = getManagedVenvDir();

        if (!fs.existsSync(getManagedPythonPath())) {
          progress.report({ message: "Creating isolated environment..." });
          outputChannel?.appendLine(`[install] ${pyBin} -m venv ${venvDir}`);
          await execAsync(pyBin, ["-m", "venv", venvDir], 60_000);
        }

        progress.report({ message: "Installing bqguard from PyPI..." });
        const venvPy = getManagedPythonPath();
        outputChannel?.appendLine(`[install] ${venvPy} -m pip install --upgrade bqguard`);
        await execAsync(venvPy, ["-m", "pip", "install", "--upgrade", "bqguard"], 180_000);

        resolvedCommand = null;
        usingFallbackEngine = false;
        promptedAutoInstall = true;

        for (const doc of vscode.workspace.textDocuments) {
          if (isSqlDocument(doc)) runCheckOnDocument(doc);
        }
        vscode.window.showInformationMessage(
          "bqguard full Python AST engine installed and active (15 rules + dbt support)!"
        );
      } catch (err: unknown) {
        const msg = err instanceof Error ? err.message : String(err);
        outputChannel?.appendLine(`[install-error] ${msg}`);
        vscode.window.showErrorMessage(
          `Automatic install failed (continuing with built-in Instant engine). See Output > bqguard for details.`
        );
      }
    }
  );
}

function getCandidateCommands(
  executable: string,
  cwd: string
): Array<{ bin: string; prefix: string[] }> {
  if (executable !== "bqguard") {
    return [{ bin: executable, prefix: [] }];
  }
  if (resolvedCommand) {
    return [resolvedCommand];
  }
  const candidates: Array<{ bin: string; prefix: string[] }> = [
    { bin: "bqguard", prefix: [] },
  ];
  for (const binPath of discoverInstalledBqGuardPaths(cwd)) {
    candidates.push({ bin: binPath, prefix: [] });
  }
  candidates.push(
    { bin: "python", prefix: ["-m", "bqguard"] },
    { bin: "python3", prefix: ["-m", "bqguard"] },
    { bin: "py", prefix: ["-m", "bqguard"] }
  );
  return candidates;
}

function execBqGuard(
  subArgs: string[],
  cwd: string,
  executable: string,
  expectJson: boolean,
  callback: (ok: boolean, stdout: string) => void
): void {
  const candidates = getCandidateCommands(executable, cwd);

  const tryNext = (idx: number): void => {
    const candidate = candidates[idx];
    execFile(
      candidate.bin,
      [...candidate.prefix, ...subArgs],
      { cwd, timeout: 15_000 },
      (err, stdout, stderr) => {
        const outStr = (stdout ?? "").trim();
        const looksValid = expectJson ? outStr.startsWith("{") : err === null || outStr.length > 0;

        if (!looksValid) {
          if (executable === "bqguard" && resolvedCommand === candidate) {
            resolvedCommand = null;
          }
          outputChannel?.appendLine(
            `[skip] ${candidate.bin} ${candidate.prefix.join(" ")} failed: ${err?.message || stderr || "no output"}`
          );
          if (idx + 1 < candidates.length) {
            tryNext(idx + 1);
            return;
          }
          callback(false, outStr);
          return;
        }

        if (executable === "bqguard") {
          resolvedCommand = candidate;
          outputChannel?.appendLine(`[ok] using ${candidate.bin} ${candidate.prefix.join(" ")}`);
        }
        callback(true, outStr);
      }
    );
  };

  tryNext(0);
}

function isSqlDocument(doc: vscode.TextDocument): boolean {
  return (
    (doc.uri.scheme === "file" || doc.uri.scheme === "untitled") &&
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

function readWorkspaceMetadataYaml(cwd: string, configuredMetaPath: string): string {
  const candidates: string[] = [];
  if (configuredMetaPath) {
    candidates.push(path.resolve(cwd, configuredMetaPath));
  }
  // Respect metadata_path declared in bqguard.yaml / .bqguard.yaml
  for (const cfgFile of ["bqguard.yaml", ".bqguard.yaml"]) {
    const cfgPath = path.join(cwd, cfgFile);
    try {
      if (fs.existsSync(cfgPath) && fs.statSync(cfgPath).isFile()) {
        const cfgText = fs.readFileSync(cfgPath, "utf8");
        const m = cfgText.match(/^\s*metadata_path\s*:\s*["']?([^"'\r\n#]+)["']?/m);
        if (m && m[1].trim()) {
          candidates.push(path.resolve(cwd, m[1].trim()));
        }
      }
    } catch {
      // ignore unreadable config
    }
  }
  candidates.push(
    path.join(cwd, "metadata.yaml"),
    path.join(cwd, "examples", "metadata.yaml")
  );

  for (const p of candidates) {
    try {
      if (fs.existsSync(p) && fs.statSync(p).isFile()) {
        return fs.readFileSync(p, "utf8");
      }
    } catch {
      // ignore unreadable files
    }
  }
  return "";
}

function updateStatusBarForDocument(doc: vscode.TextDocument | undefined): void {
  if (!doc || !isSqlDocument(doc)) {
    statusBarItem.hide();
    return;
  }
  const diagnostics = diagnosticCollection.get(doc.uri) ?? [];
  const errors = diagnostics.filter((d) => d.severity === vscode.DiagnosticSeverity.Error).length;
  const warnings = diagnostics.filter((d) => d.severity === vscode.DiagnosticSeverity.Warning).length;
  const modeTag = usingFallbackEngine ? " (Instant)" : "";
  if (errors === 0 && warnings === 0) {
    statusBarItem.text = `$(shield) bqguard${modeTag}: OK`;
  } else {
    statusBarItem.text = `$(shield) bqguard${modeTag}: ${errors}E / ${warnings}W`;
  }
  statusBarItem.tooltip = usingFallbackEngine
    ? "Running built-in Zero-Python engine. Run 'bqguard: Install Full Python Engine (Auto)' for full sqlglot AST & dbt support."
    : "Click to run bqguard FinOps check on current SQL file";
  statusBarItem.show();
}

function applyFindingsToDocument(
  doc: vscode.TextDocument,
  findings: BqGuardFinding[],
  parseError?: string | null
): void {
  const diagnostics: vscode.Diagnostic[] = [];

  if (parseError) {
    const range = new vscode.Range(0, 0, 0, Math.max(1, doc.lineAt(0).text.length));
    const diag = new vscode.Diagnostic(
      range,
      `bqguard parse error: ${parseError}`,
      vscode.DiagnosticSeverity.Error
    );
    diag.source = "bqguard";
    diagnostics.push(diag);
  }

  for (const f of findings) {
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
  if (vscode.window.activeTextEditor?.document.uri.toString() === doc.uri.toString()) {
    updateStatusBarForDocument(doc);
  }
}

function maybePromptAutoInstall(): void {
  if (promptedAutoInstall) return;
  promptedAutoInstall = true;
  vscode.window
    .showInformationMessage(
      "bqguard is active in Instant Zero-Python mode. Install the full Python AST engine (15 rules + dbt) automatically?",
      "Install Full Engine (1-Click)",
      "Later"
    )
    .then((choice) => {
      if (choice === "Install Full Engine (1-Click)") {
        void installManagedEngine();
      }
    });
}

function runFallbackCheckOnDocument(doc: vscode.TextDocument, cwd: string, metadataPath: string): void {
  usingFallbackEngine = true;
  const metaYaml = readWorkspaceMetadataYaml(cwd, metadataPath);
  const findings = analyzeSqlFallback(doc.getText(), metaYaml);
  applyFindingsToDocument(doc, findings, null);
  maybePromptAutoInstall();
}

function runCheckOnDocument(doc: vscode.TextDocument): void {
  if (!isSqlDocument(doc)) return;

  const cfg = getConfig();
  const cwd =
    vscode.workspace.getWorkspaceFolder(doc.uri)?.uri.fsPath ??
    (doc.uri.scheme === "file"
      ? path.dirname(doc.fileName)
      : vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ?? process.cwd());

  // Unsaved untitled buffers cannot be read from disk by CLI — analyze instantly in-memory
  if (doc.uri.scheme === "untitled") {
    runFallbackCheckOnDocument(doc, cwd, cfg.metadataPath);
    return;
  }

  const args = ["check", doc.fileName, "--dialect", cfg.dialect, "--format", "json"];
  if (cfg.metadataPath) {
    args.push("--metadata", cfg.metadataPath);
  }

  execBqGuard(args, cwd, cfg.executable, true, (ok, stdout) => {
    if (!ok) {
      outputChannel?.appendLine("[fallback] CLI unavailable — using built-in Zero-Python engine.");
      runFallbackCheckOnDocument(doc, cwd, cfg.metadataPath);
      return;
    }

    if (!stdout || !stdout.trim()) return;

    let parsed: BqGuardJsonOutput;
    try {
      parsed = JSON.parse(stdout) as BqGuardJsonOutput;
    } catch {
      runFallbackCheckOnDocument(doc, cwd, cfg.metadataPath);
      return;
    }

    usingFallbackEngine = false;
    const report = parsed.reports?.[0];
    applyFindingsToDocument(doc, report?.findings ?? [], report?.parse_error);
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

  const applyFallbackFix = (): void => {
    const res = fixSqlFallback(doc.getText());
    if (!res.changed) {
      vscode.window.showInformationMessage("No auto-fixable issues (BQ003/BQ005) found.");
      return;
    }
    const fullRange = new vscode.Range(
      doc.positionAt(0),
      doc.positionAt(doc.getText().length)
    );
    const edit = new vscode.WorkspaceEdit();
    edit.replace(doc.uri, fullRange, res.fixedSql);
    vscode.workspace.applyEdit(edit).then(() => {
      if (doc.uri.scheme === "untitled") {
        runFallbackCheckOnDocument(doc, cwd, cfg.metadataPath);
        vscode.window.showInformationMessage("bqguard surgical auto-fix applied (BQ003/BQ005).");
        return;
      }
      doc.save().then(() => {
        runFallbackCheckOnDocument(doc, cwd, cfg.metadataPath);
        vscode.window.showInformationMessage("bqguard surgical auto-fix applied (BQ003/BQ005).");
      });
    });
  };

  if (usingFallbackEngine || doc.uri.scheme === "untitled") {
    applyFallbackFix();
    return;
  }

  const args = ["check", doc.fileName, "--dialect", cfg.dialect, "--fix"];
  if (cfg.metadataPath) {
    args.push("--metadata", cfg.metadataPath);
  }

  doc.save().then(() => {
    execBqGuard(args, cwd, cfg.executable, false, (ok) => {
      if (!ok) {
        applyFallbackFix();
        return;
      }
      setTimeout(() => {
        vscode.workspace.openTextDocument(doc.uri).then((freshDoc) => {
          runCheckOnDocument(freshDoc);
        });
      }, 150);
      vscode.window.showInformationMessage("bqguard surgical auto-fix applied (BQ003/BQ005).");
    });
  });
}

class BqGuardQuickFixProvider implements vscode.CodeActionProvider {
  public static readonly providedCodeActionKinds = [vscode.CodeActionKind.QuickFix];

  provideCodeActions(
    document: vscode.TextDocument,
    _range: vscode.Range,
    context: vscode.CodeActionContext
  ): vscode.CodeAction[] {
    const actions: vscode.CodeAction[] = [];
    for (const diag of context.diagnostics) {
      if (diag.source !== "bqguard") continue;
      const ruleId = typeof diag.code === "object" ? String(diag.code.value) : String(diag.code ?? "");
      if (!ruleId.startsWith("BQ")) continue;

      if (AUTO_FIXABLE_RULES.has(ruleId)) {
        const fixAction = new vscode.CodeAction(
          `bqguard: Apply surgical auto-fix (${ruleId})`,
          vscode.CodeActionKind.QuickFix
        );
        fixAction.command = {
          command: "bqguard.fixFile",
          title: "bqguard: Apply Safe Auto-Fix",
        };
        fixAction.diagnostics = [diag];
        fixAction.isPreferred = true;
        actions.push(fixAction);
      }

      const lineIdx = diag.range.start.line;
      const lineText = document.lineAt(lineIdx).text;
      const indentMatch = lineText.match(/^(\s*)/);
      const indent = indentMatch ? indentMatch[1] : "";
      const ignoreAction = new vscode.CodeAction(
        `bqguard: Ignore ${ruleId} on this line (-- bqguard: ignore=${ruleId})`,
        vscode.CodeActionKind.QuickFix
      );
      const edit = new vscode.WorkspaceEdit();
      edit.insert(
        document.uri,
        new vscode.Position(lineIdx, 0),
        `${indent}-- bqguard: ignore=${ruleId}\n`
      );
      ignoreAction.edit = edit;
      ignoreAction.diagnostics = [diag];
      actions.push(ignoreAction);
    }
    return actions;
  }
}

export function activate(context: vscode.ExtensionContext): void {
  globalStoragePath = context.globalStorageUri.fsPath;
  outputChannel = vscode.window.createOutputChannel("bqguard");
  diagnosticCollection = vscode.languages.createDiagnosticCollection("bqguard");
  statusBarItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBarItem.command = "bqguard.checkFile";
  statusBarItem.tooltip = "Click to run bqguard FinOps check on current SQL file";

  context.subscriptions.push(
    outputChannel,
    diagnosticCollection,
    statusBarItem,
    vscode.commands.registerCommand("bqguard.checkFile", () => {
      const doc = vscode.window.activeTextEditor?.document;
      if (doc) runCheckOnDocument(doc);
    }),
    vscode.commands.registerCommand("bqguard.fixFile", runAutoFixOnActiveEditor),
    vscode.commands.registerCommand("bqguard.installEngine", () => {
      void installManagedEngine();
    }),
    vscode.commands.registerCommand("bqguard.openPlayground", () => {
      vscode.env.openExternal(vscode.Uri.parse("https://bqguard.pages.dev"));
    }),
    vscode.languages.registerCodeActionsProvider(
      [{ language: "sql" }, { language: "jinja-sql" }, { pattern: "**/*.sql" }],
      new BqGuardQuickFixProvider(),
      { providedCodeActionKinds: BqGuardQuickFixProvider.providedCodeActionKinds }
    ),
    vscode.workspace.onDidOpenTextDocument(runCheckOnDocument),
    vscode.workspace.onDidSaveTextDocument((doc) => {
      if (getConfig().checkOnSave) runCheckOnDocument(doc);
    }),
    vscode.workspace.onDidCloseTextDocument((doc) => {
      diagnosticCollection.delete(doc.uri);
    }),
    vscode.window.onDidChangeActiveTextEditor((editor) => {
      updateStatusBarForDocument(editor?.document);
      if (editor?.document && isSqlDocument(editor.document) && !diagnosticCollection.has(editor.document.uri)) {
        runCheckOnDocument(editor.document);
      }
    }),
    vscode.workspace.onDidChangeConfiguration((e) => {
      if (e.affectsConfiguration("bqguard")) {
        resolvedCommand = null;
        promptedAutoInstall = false;
        for (const doc of vscode.workspace.textDocuments) {
          if (isSqlDocument(doc)) runCheckOnDocument(doc);
        }
      }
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
