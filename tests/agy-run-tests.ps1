param([string]$Launcher = (Join-Path (Split-Path $PSScriptRoot -Parent) 'skills/orchestra/scripts/agy-run.ps1'))
# Contract tests for agy-run.ps1. A fake agy.exe (compiled below) records the exact argv, working directory and stdin
# it receives and replays canned stream-json output, so the real Antigravity CLI is never called.
$ErrorActionPreference = 'Stop'
$utf8 = New-Object Text.UTF8Encoding($false)
$root = Join-Path ([IO.Path]::GetTempPath()) ('agy-run-tests-' + [guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($root)
$psExe = (Get-Command powershell.exe).Source
$savedAgy = $env:ORCHESTRA_AGY; $savedMode = $env:AGY_RUN_TEST_MODE
$conversation = '11111111-2222-3333-4444-555555555555'
$script:checks = 0
$caseLimitSec = 60   # Upper bound for one foreground case; normal cases take a few seconds.
function Assert($Value, [string]$Message) { if (-not $Value) { throw "FAIL: $Message" }; $script:checks++ }
$mock = @'
using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading;
public class FakeAgy {
    const string Conv = "11111111-2222-3333-4444-555555555555";
    static string J(string s) {
        var b = new StringBuilder("\"");
        foreach (char c in s) {
            if (c == '"' || c == '\\') b.Append('\\').Append(c);
            else if (c == '\n') b.Append("\\n"); else if (c == '\r') b.Append("\\r"); else if (c == '\t') b.Append("\\t");
            else if (c < ' ') b.Append("\\u").Append(((int)c).ToString("x4"));
            else b.Append(c);
        }
        return b.Append('"').ToString();
    }
    static void Emit(string line) { Console.Out.Write(line + "\n"); Console.Out.Flush(); }
    static string Usage(int input, int output, int cache) {
        return "{\"input_tokens\":" + input + ",\"output_tokens\":" + output + ",\"thinking_tokens\":19,\"cache_read_tokens\":" + cache + ",\"total_tokens\":" + (input + output) + "}";
    }
    static string Result(string conv, string status, string response, string error, string reason, string usage) {
        return "{\"event\":\"result\",\"result\":{\"conversation_id\":" + J(conv) + ",\"status\":" + J(status) + ",\"response\":" + J(response) +
            (error == null ? "" : ",\"error\":" + J(error)) + ",\"duration_seconds\":1.5,\"num_turns\":1,\"usage\":" + usage +
            (reason == null ? "" : ",\"finished_reason\":" + J(reason)) + "}}";
    }
    static string Step(string state, string delta) {
        return "{\"event\":\"step_update\",\"step_update\":{\"conversation_id\":" + J(Conv) + ",\"step_index\":1,\"state\":" + J(state) +
            ",\"step_type\":\"agent_response\",\"text_delta\":" + J(delta) + "}}";
    }
    static void SpawnChild(string cwd) {
        var info = new ProcessStartInfo(Process.GetCurrentProcess().MainModule.FileName, "child");
        info.UseShellExecute = false; info.CreateNoWindow = true; Process.Start(info);
        var pidFile = Path.Combine(cwd, "child.pid");
        for (int i = 0; i < 200 && !File.Exists(pidFile); i++) Thread.Sleep(25);
    }
    public static int Main(string[] args) {
        var utf8 = new UTF8Encoding(false); Console.OutputEncoding = utf8;
        var cwd = Directory.GetCurrentDirectory();
        if (args.Length == 1 && args[0] == "child") {
            File.WriteAllText(Path.Combine(cwd, "child.pid"), Process.GetCurrentProcess().Id.ToString());
            Console.Out.Write("child-ready\n"); Console.Out.Flush(); Console.Error.WriteLine("child-holds-stderr"); Thread.Sleep(300000); return 0;
        }
        File.WriteAllText(Path.Combine(cwd, "args.txt"), string.Join("\0", args), utf8);
        File.WriteAllText(Path.Combine(cwd, "agy.pid"), Process.GetCurrentProcess().Id.ToString());
        var stdin = new MemoryStream(); Console.OpenStandardInput().CopyTo(stdin);
        File.WriteAllText(Path.Combine(cwd, "stdin.txt"), stdin.Length.ToString());
        var mode = Environment.GetEnvironmentVariable("AGY_RUN_TEST_MODE") ?? "done";
        if (mode == "echoargs") return 0;
        int at = Array.IndexOf(args, "--model"); var model = at >= 0 && at + 1 < args.Length ? args[at + 1] : "";
        if (mode == "wrongmodel") model = "gemini-3-pro";
        if (mode == "fail") {
            Emit(Result("", "ERROR", "", "invalid model selection: fake", "error", Usage(0, 0, 0)));
            Console.Error.WriteLine("error: invalid model selection: fake"); return 1;
        }
        if (mode == "failnoerr") { Console.Error.Write("first\nsecond\nlast stderr line\n\n"); return 2; }
        if (mode == "hang" || mode == "wrongmodel") SpawnChild(cwd);
        Emit("{\"event\":\"init\",\"conversation_id\":" + J(Conv) + ",\"init\":{\"model\":" + J(model) + ",\"cwd\":" + J(cwd) + ",\"tools\":[\"read_file\",\"run_command\"]}}");
        if (mode == "hang" || mode == "wrongmodel") { Thread.Sleep(300000); return 0; }
        Emit("plain text that is not JSON");
        Emit(Step("ACTIVE", "Hello "));
        Emit(Step("DONE", "world"));
        if (mode == "nores") return 0;
        if (mode == "ptimeout") {
            Console.Error.WriteLine("AGY_ERROR: {\"status\":\"DEADLINE_EXCEEDED\",\"message\":\"print timeout\"}");
            Emit(Result(Conv, "ERROR", "Partial answer", "print timeout after 2s with the turn still in progress; the response is partial", "print_timeout", Usage(5000, 100, 0)));
            return 3;
        }
        string message = "Files changed: hello.txt\nChecks: fake agy passed.\nRisks: none.\n";
        if (mode == "long") { message = new string('x', 250) + "\n"; for (int i = 0; i < 20; i++) message += "line " + i + "\n"; }
        Emit(Result(Conv, "SUCCESS", message, null, null, Usage(6000, 2000, 4000)));
        if (mode == "linger") SpawnChild(cwd);
        return 0;
    }
}
'@
function Read-Args([string]$Project) {
    $path = Join-Path $Project 'args.txt'
    if (-not [IO.File]::Exists($path)) { return $null }
    return ,([IO.File]::ReadAllText($path, $utf8).Split([char]0))
}
function Read-Record([string]$Project) {
    $runs = Join-Path $Project '.orchestra/runs'
    if (-not [IO.Directory]::Exists($runs)) { return $null }
    $meta = Get-ChildItem -LiteralPath $runs | Where-Object { $_.Extension -eq '.json' } | Select-Object -First 1
    if (-not $meta) { return $null }
    return [IO.File]::ReadAllText($meta.FullName, $utf8) | ConvertFrom-Json
}
function Run-Case([string]$Name, [string]$Mode = 'done', [hashtable]$Parameters = @{}, [string]$Script = $Launcher, [hashtable]$Environment = @{}, [int]$LimitSec = $caseLimitSec) {
    $project = Join-Path $root ($Name + ' project'); [void][IO.Directory]::CreateDirectory($project)
    $env:AGY_RUN_TEST_MODE = $Mode
    # A PowerShell wrapper preserves quotes and newlines that PS5.1's native argument marshalling would change.
    $bound = @{ Project = $project }; foreach ($key in $Parameters.Keys) { $bound[$key] = $Parameters[$key] }
    $argumentFile = Join-Path $root ($Name + '.clixml'); $bound | Export-Clixml -LiteralPath $argumentFile -Encoding UTF8
    $wrapper = Join-Path $root ($Name + '-invoke.ps1')
    $template = @'
$ErrorActionPreference = 'Stop'
$parameters = Import-Clixml -LiteralPath 'ARGUMENTS'
try { & 'SCRIPT' @parameters } catch { 'WRAPPER-ERROR: ' + $_.Exception.Message; exit 3 }
exit $LASTEXITCODE
'@
    $code = $template.Replace('ARGUMENTS', $argumentFile.Replace("'", "''")).Replace('SCRIPT', $Script.Replace("'", "''"))
    [IO.File]::WriteAllText($wrapper, $code, (New-Object Text.UTF8Encoding($true)))
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $psExe; $info.UseShellExecute = $false; $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true; $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
    $info.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + $wrapper + '"'
    # The child inherits this process's environment at start, so set the case's variables only around the start.
    $saved = @{}
    foreach ($key in $Environment.Keys) { $saved[$key] = [Environment]::GetEnvironmentVariable($key); [Environment]::SetEnvironmentVariable($key, $Environment[$key]) }
    try { $process = [Diagnostics.Process]::Start($info) } finally {
        foreach ($key in $saved.Keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key]) }
    }
    try {
        $process.StandardInput.Close()
        $stdout = $process.StandardOutput.ReadToEndAsync(); $stderr = $process.StandardError.ReadToEndAsync()
        # A hung runner (for example one that no longer closes agy's stdin) fails the case instead of stalling the suite.
        if (-not $process.WaitForExit($LimitSec * 1000)) {
            Stop-Tree $process
            throw "FAIL: case '$Name' timed out after ${LimitSec}s"
        }
        $process.WaitForExit(); $exitCode = $process.ExitCode
        $text = $stdout.Result -replace '\r?\n\z', ''
        $lines = @(); if ($text) { $lines = @($text -split '\r?\n') }
    } finally { $process.Dispose() }
    return [pscustomobject]@{ Project = $project; Lines = $lines; Text = ($lines -join "`n"); ExitCode = $exitCode; Record = (Read-Record $project); Args = (Read-Args $project) }
}
function Stop-Tree([Diagnostics.Process]$Process) {
    # Kill the wrapper and everything under it; agy-run's job object also ends agy when the runner dies.
    $ErrorActionPreference = 'Continue'
    try { & (Join-Path $env:SystemRoot 'System32\taskkill.exe') /T /F /PID $Process.Id 2>&1 | Out-Null } catch { }
    if (-not $Process.WaitForExit(10000)) { try { $Process.Kill() } catch { } }
}
function Start-Background([string]$Name, [string]$Mode, [string]$Extra) {
    $project = Join-Path $root ($Name + ' project'); [void][IO.Directory]::CreateDirectory($project)
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $psExe; $info.UseShellExecute = $false; $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true; $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
    $info.EnvironmentVariables['AGY_RUN_TEST_MODE'] = $Mode; $info.EnvironmentVariables['ORCHESTRA_AGY'] = $fake
    $info.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + $Launcher + '" -Project "' + $project + '" -Prompt test ' + $Extra
    $process = [Diagnostics.Process]::Start($info); $process.StandardInput.Close()
    return [pscustomobject]@{ Process = $process; Out = $process.StandardOutput.ReadToEndAsync(); Err = $process.StandardError.ReadToEndAsync(); Project = $project }
}
function Test-Gone([string]$Project, [string]$File) {
    # True when the fake process whose pid is in $File no longer runs (pid reuse is ruled out by the process name).
    $path = Join-Path $Project $File
    if (-not [IO.File]::Exists($path)) { return $false }
    $workerId = [int][IO.File]::ReadAllText($path); $until = [DateTime]::UtcNow.AddSeconds(5)
    $alive = { Get-Process -Id $workerId -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -eq 'fake agy' } }
    while ((& $alive) -and [DateTime]::UtcNow -lt $until) { Start-Sleep -Milliseconds 50 }
    return -not (& $alive)
}
function Index-Of($Values, [string]$Value) { for ($i = 0; $i -lt $Values.Count; $i++) { if ($Values[$i] -ceq $Value) { return $i } }; return -1 }
$hang = $null; $linger = $null
try {
    $fake = Join-Path $root 'fake agy.exe'; $env:ORCHESTRA_AGY = $fake
    Add-Type -TypeDefinition $mock -OutputAssembly $fake -OutputType ConsoleApplication

    # Static contract: parser, parameter set, environment use, neon-only assertion.
    $tokens = $null; $errors = $null
    $ast = [Management.Automation.Language.Parser]::ParseFile($Launcher, [ref]$tokens, [ref]$errors)
    Assert ($errors.Count -eq 0 -and $PSVersionTable.PSVersion.Major -eq 5) 'PS5.1 parser clean'
    $source = [IO.File]::ReadAllText($Launcher, $utf8)
    Assert ($source -notmatch '[^\x00-\x7F]') 'Runner is ASCII (PS5.1 reads BOM-less scripts as ANSI)'
    $names = @($ast.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath } | Sort-Object)
    Assert (($names -join ',') -eq 'Effort,Project,Prompt,PromptFile,Resume,TimeoutMin') 'Exact parameter set; there is no -Model parameter'
    Assert ($null -ne $ast.ParamBlock.Attributes.Where({ $_.TypeName.Name -eq 'CmdletBinding' })[0]) 'CmdletBinding rejects unknown parameters'
    $effortParameter = $ast.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'Effort' }
    Assert ($effortParameter.Extent.Text -match "ValidateSet\('low', 'medium', 'high', 'xhigh'\)") 'Effort limited to low|medium|high|xhigh'
    $envNames = @($ast.FindAll({ param($node) $node -is [Management.Automation.Language.VariableExpressionAst] -and $node.VariablePath.DriveName -eq 'env' }, $true) |
        ForEach-Object { $_.VariablePath.UserPath.Substring(4).ToUpperInvariant() } | Sort-Object -Unique)
    Assert (($envNames -join ',') -eq 'LOCALAPPDATA,ORCHESTRA_AGY') 'Only ORCHESTRA_AGY and LOCALAPPDATA are read from the environment'
    Assert ($source -notmatch '(?i)GetEnvironmentVariable|Environment\]::|env:\\|Get-ChildItem\s+env:') 'No other environment access'
    $slugLine = '$model = ''gemini-4-neon-'' + $effortName'
    Assert ($source.Contains($slugLine) -and $source.Contains('$effortName = $Effort.ToLowerInvariant()')) 'Model built only from the validated effort'
    Assert ($source.Contains('''^gemini-4-neon-(low|medium|high|xhigh)\z''') -and $source.Contains('if ($model -cnotmatch $neonPattern)') -and $source.Contains('Assert-Neon $arguments')) 'Neon-only assertion runs before launch'

    # Slow cases run in the background while the rest of the suite runs.
    $hang = Start-Background 'hang' 'hang' '-TimeoutMin 0.02'
    $linger = Start-Background 'linger' 'linger' ''

    # Done path: first line, usage numbers, exact argv, stdin, working directory, run files, metadata.
    $done = Run-Case 'done' 'done' @{ Prompt = 'two words' }
    Assert ($done.ExitCode -eq 0 -and $done.Record.status -eq 'done') 'Done run succeeds'
    Assert ($done.Lines[0] -cmatch ('^\[agy-run\] agy-\d{8}-\d{6}-[a-f0-9]{4} done conv=' + $conversation + ' \d+\.\d+s in=10\.0k cached=40% out=2\.0k$')) 'First line format and usage numbers'
    Assert ($done.Lines.Count -eq 4 -and ($done.Lines[1..3] -join '|') -ceq 'Files changed: hello.txt|Checks: fake agy passed.|Risks: none.') 'Final message printed in full'
    $flags = @('--model', 'gemini-4-neon-medium', '--output-format', 'stream-json', '--dangerously-skip-permissions', '--disable-slash-commands')
    Assert ($done.Args.Count -eq 7 -and ($done.Args[0..5] -join "`n") -ceq ($flags -join "`n")) 'Exact flags in order'
    Assert ($done.Args[6].StartsWith("--print=two words`n`n", [StringComparison]::Ordinal)) 'Prompt sent as one --print=<prompt> token'
    $rules = $done.Args[6].Substring('--print=two words'.Length)
    foreach ($phrase in @('Windows PowerShell 5.1', 'no `&&` or `||`', 'output small', 'commit, push, reset, rebase, checkout of other branches, stash', 'Co-Authored-By', '"Generated with"', 'browser tools only when the task is about a web page', 'If blocked, stop and say exactly what is missing.', 'Final message under 300 words')) {
        Assert ($rules.Contains($phrase)) "Fixed rule present: $phrase"
    }
    Assert ($done.Args -notcontains '--print-timeout' -and $done.Args -notcontains '--conversation') 'No --print-timeout when TimeoutMin is 0, no --conversation without -Resume'
    Assert ([IO.File]::ReadAllText((Join-Path $done.Project 'stdin.txt')) -eq '0') 'agy stdin is closed and empty'
    # A runner that leaves agy's stdin open hangs; the case limit turns that into a FAIL and kills the tree.
    $stdinLine = '$child.Input.Dispose()'
    Assert ($source.Contains($stdinLine)) 'Runner closes agy stdin'
    $mutant = Join-Path $root 'mutant-stdin.ps1'; [IO.File]::WriteAllText($mutant, $source.Replace($stdinLine, '$null = $child.Input'), $utf8)
    $hung = $null; try { [void](Run-Case 'mutant-stdin' 'done' @{ Prompt = 'x' } $mutant -LimitSec 10) } catch { $hung = $_.Exception.Message }
    Assert ($hung -ceq "FAIL: case 'mutant-stdin' timed out after 10s") "Hung runner fails the case instead of stalling the suite ($hung)"
    Assert (Test-Gone (Join-Path $root 'mutant-stdin project') 'agy.pid') 'Hung case leaves no surviving agy'
    $r = $done.Record
    foreach ($field in @('id', 'worker', 'status', 'conversation_id', 'resume', 'model', 'effort', 'project', 'seconds', 'input_tokens', 'cached_input_tokens', 'output_tokens', 'thinking_tokens', 'prompt_chars', 'exit_code', 'finished_reason', 'error', 'started', 'finished')) {
        Assert ($r.PSObject.Properties.Name -contains $field) "JSON field $field"
    }
    Assert ($r.worker -eq 'agy' -and $r.model -ceq 'gemini-4-neon-medium' -and $r.effort -ceq 'medium' -and $r.project -eq $done.Project -and $r.conversation_id -eq $conversation -and $null -eq $r.resume -and $null -eq $r.error) 'Metadata identity fields'
    Assert ($r.input_tokens -eq 10000 -and $r.cached_input_tokens -eq 4000 -and $r.output_tokens -eq 2000 -and $r.thinking_tokens -eq 19 -and $r.exit_code -eq 0 -and $r.prompt_chars -eq 9) 'Metadata usage: in = input + cache_read'
    Assert ([DateTime]::Parse($r.finished) -ge [DateTime]::Parse($r.started) -and $r.seconds -ge 0) 'Valid timestamps'
    $runs = Join-Path $done.Project '.orchestra/runs'
    $files = @(Get-ChildItem -LiteralPath $runs | ForEach-Object { $_.Name } | Sort-Object)
    $expectedFiles = @('.err.log', '.json', '.jsonl', '.last.md' | ForEach-Object { $r.id + $_ } | Sort-Object)
    Assert (($files -join ',') -ceq ($expectedFiles -join ',') -and $r.id -cmatch '^agy-\d{8}-\d{6}-[a-f0-9]{4}$') 'Exactly four run files named <id>.* with an agy- id'
    Assert ([IO.File]::ReadAllText((Join-Path $done.Project '.orchestra/.gitignore'), $utf8) -eq "*`n") 'Ignore file created'
    Assert ([IO.File]::ReadAllText((Join-Path $runs ($r.id + '.last.md')), $utf8) -ceq "Files changed: hello.txt`nChecks: fake agy passed.`nRisks: none.`n") 'last.md holds result.response'
    $raw = [IO.File]::ReadAllText((Join-Path $runs ($r.id + '.jsonl')), $utf8)
    Assert ($raw.Contains('plain text that is not JSON') -and $raw.Contains('"event":"result"')) 'Raw stdout kept in .jsonl, non-JSON lines tolerated'

    # Model slug for every effort; case is normalized; nothing else is accepted.
    $index = 0
    foreach ($effort in @('low', 'medium', 'high', 'xhigh', 'HIGH')) {
        $index++; $slug = 'gemini-4-neon-' + $effort.ToLowerInvariant()
        $case = Run-Case ("effort-$index") 'done' @{ Prompt = 'x'; Effort = $effort }
        Assert ($case.ExitCode -eq 0 -and $case.Args[0] -ceq '--model' -and $case.Args[1] -ceq $slug -and $case.Record.model -ceq $slug -and $case.Record.effort -ceq $effort.ToLowerInvariant()) "Effort $effort runs $slug"
    }
    $index = 0
    foreach ($bad in @('ultra', 'gemini-3-pro', 'minimal', '')) {
        $index++; $case = Run-Case ("bad-effort-$index") 'done' @{ Prompt = 'x'; Effort = $bad }
        Assert ($case.ExitCode -ne 0 -and $null -eq $case.Args -and $null -eq $case.Record -and $case.Text.Contains('WRAPPER-ERROR')) "Invalid effort '$bad' rejected before launch"
    }
    $modelCase = Run-Case 'model-parameter' 'done' @{ Prompt = 'x'; Model = 'gemini-3-pro' }
    Assert ($modelCase.ExitCode -ne 0 -and $null -eq $modelCase.Args -and $modelCase.Text -match "parameter name 'Model'") '-Model is not a parameter'

    # Environment variables cannot pick another model; the fake binary path cannot either.
    $envCase = Run-Case 'env-model' 'done' @{ Prompt = 'x' } -Environment @{ AGY_MODEL = 'gemini-3-pro'; ORCHESTRA_AGY_MODEL = 'gemini-3-pro'; ORCHESTRA_MODEL = 'gemini-3-pro'; GEMINI_MODEL = 'gemini-3-pro'; MODEL = 'gemini-3-pro' }
    Assert ($envCase.ExitCode -eq 0 -and $envCase.Args[1] -ceq 'gemini-4-neon-medium' -and $envCase.Record.model -ceq 'gemini-4-neon-medium' -and -not ($envCase.Args -match 'gemini-3')) 'Environment cannot select another model'

    # The neon-only assertion refuses any other slug before launch (mutated copies of the runner).
    $index = 0
    foreach ($mutation in @('$model = ''gemini-3-pro''', '$model = ''gemini-4-neon-medium-preview''', '$model = ''Gemini-4-Neon-High''', '$model = ''gemini-4-neon-'' + $effortName + "`n"')) {
        $index++; $mutant = Join-Path $root "mutant-$index.ps1"; [IO.File]::WriteAllText($mutant, $source.Replace($slugLine, $mutation), $utf8)
        $case = Run-Case ("mutant-$index") 'done' @{ Prompt = 'x' } $mutant
        Assert ($case.ExitCode -eq 1 -and $null -eq $case.Args -and $case.Record.status -eq 'failed' -and $null -eq $case.Record.model -and $case.Text.Contains('Neon-only guard')) "Neon-only assertion refuses mutation $index and records no model"
    }
    $flagsLine = '$arguments = @(''--model'', $model, '
    Assert ($source.Contains($flagsLine)) 'Argument list starts with --model'
    $mutant = Join-Path $root 'mutant-flags.ps1'; [IO.File]::WriteAllText($mutant, $source.Replace($flagsLine, '$arguments = @(''--model'', ''gemini-3-pro'', ''--model'', $model, '), $utf8)
    $case = Run-Case 'mutant-flags' 'done' @{ Prompt = 'x' } $mutant
    Assert ($case.ExitCode -eq 1 -and $null -eq $case.Args -and $case.Text.Contains('Neon-only guard')) 'Command-line neon assertion refuses a second --model'

    # agy reporting another model in its init event stops the run and the whole tree.
    $wrong = Run-Case 'wrongmodel' 'wrongmodel' @{ Prompt = 'x' }
    Assert ($wrong.ExitCode -eq 1 -and $wrong.Record.status -eq 'failed' -and $wrong.Record.error -match "Neon-only guard: agy reported model 'gemini-3-pro'" -and $wrong.Record.seconds -lt 30) 'Init model mismatch stops the worker'
    Assert ((Test-Gone $wrong.Project 'agy.pid') -and (Test-Gone $wrong.Project 'child.pid')) 'Init model mismatch leaves no surviving process'

    # Resume and print timeout.
    $resume = Run-Case 'resume' 'done' @{ Prompt = 'continue'; Resume = 'conv-123_abc.def'; Effort = 'high'; TimeoutMin = 120 }
    $at = Index-Of $resume.Args '--conversation'
    Assert ($resume.ExitCode -eq 0 -and $at -gt 0 -and $resume.Args[$at + 1] -ceq 'conv-123_abc.def' -and $resume.Record.resume -eq 'conv-123_abc.def') 'Resume passes --conversation <id>'
    $at = Index-Of $resume.Args '--print-timeout'
    Assert ($at -gt 0 -and $resume.Args[$at + 1] -ceq '7200s' -and $resume.Args[-1].StartsWith('--print=continue', [StringComparison]::Ordinal) -and $resume.Args[1] -ceq 'gemini-4-neon-high') 'TimeoutMin passes --print-timeout <seconds>s; --print stays last'
    Assert ($resume.Record.conversation_id -eq $conversation) 'Conversation id taken from events'
    $badResume = Run-Case 'bad-resume' 'done' @{ Prompt = 'x'; Resume = '--model' }
    Assert ($badResume.ExitCode -eq 1 -and $null -eq $badResume.Args -and $badResume.Text.Contains('-Resume must be an agy conversation id')) 'Resume id that looks like a flag is refused'
    $newlineResume = Run-Case 'newline-resume' 'done' @{ Prompt = 'x'; Resume = "abc`n" }
    Assert ($newlineResume.ExitCode -eq 1 -and $null -eq $newlineResume.Args -and $newlineResume.Text.Contains('-Resume must be an agy conversation id')) 'Resume id with a trailing newline is refused'

    # Prompt round-trip through argv: quotes, backslashes, trailing backslash, newlines, tab, unicode, leading dash.
    $tricky = '-starts with a dash --model=gemini-3-pro "double" ''single'' back\slash two\\ quote\"after \\"x' + "`ttab`nnewline`r`ncrlf " +
        [char]0xe9 + ' ' + [char]0x4e2d + ' ' + [char]0xD83D + [char]0xDE00 + ' trailing\'
    $trip = Run-Case 'roundtrip' 'done' @{ Prompt = $tricky }
    Assert ($trip.ExitCode -eq 0 -and $trip.Args.Count -eq 7 -and $trip.Args[6] -ceq ('--print=' + $tricky + $rules)) 'Prompt round-trips exactly through argv'
    $dash = Run-Case 'dash' 'done' @{ Prompt = '-' }
    Assert ($dash.ExitCode -eq 0 -and $dash.Args[6] -ceq ('--print=-' + $rules)) 'Prompt "-" is sent literally, not as a flag'
    $quoteFunction = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Quote-Argument' }, $true).Extent.Text
    . ([scriptblock]::Create($quoteFunction))
    $samples = @('first', '', 'plain', 'two words', 'trail\', 'trail\\', 'space trail\', 'a"b', 'a\"b', 'a\\"b', '"', '\', '\\server\share\', "tab`there", "new`nline", '-p', '--print=-x "y" z\', ' ', '\"', 'C:\Program Files\', ('x' + [char]0x4e2d + '\'), ('x\' + "`n"), ('x\\' + "`r`n"))
    $echoDir = Join-Path $root 'echo'; [void][IO.Directory]::CreateDirectory($echoDir)
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $fake; $info.UseShellExecute = $false; $info.CreateNoWindow = $true; $info.WorkingDirectory = $echoDir
    $info.RedirectStandardInput = $true; $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
    $info.EnvironmentVariables['AGY_RUN_TEST_MODE'] = 'echoargs'
    $info.Arguments = ($samples | ForEach-Object { Quote-Argument $_ }) -join ' '
    $echo = [Diagnostics.Process]::Start($info); $echo.StandardInput.Close()
    Assert ($echo.WaitForExit(15000)) 'Echo fake exits'
    $echoed = Read-Args $echoDir
    Assert ($echoed.Count -eq $samples.Count -and ($echoed -join "`n") -ceq ($samples -join "`n")) 'Quote-Argument round-trips tricky strings (MSVC rules)'

    # Prompt sources: file with BOM, stdin, mutual exclusion, empty.
    $fileText = 'file prompt ' + [char]0xe9 + ' "q" C:\dir\'
    $promptFile = Join-Path $root 'bom prompt.txt'; [IO.File]::WriteAllText($promptFile, $fileText, (New-Object Text.UTF8Encoding($true)))
    Assert ([IO.File]::ReadAllBytes($promptFile)[0] -eq 0xEF) 'Prompt file has a BOM'
    $fileCase = Run-Case 'promptfile' 'done' @{ PromptFile = $promptFile }
    Assert ($fileCase.ExitCode -eq 0 -and $fileCase.Args[6] -ceq ('--print=' + $fileText + $rules) -and $fileCase.Record.prompt_chars -eq $fileText.Length) 'Prompt file read as UTF-8 without the BOM'
    $stdinProject = Join-Path $root 'stdin project'; [void][IO.Directory]::CreateDirectory($stdinProject)
    $env:AGY_RUN_TEST_MODE = 'done'
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $psExe; $info.UseShellExecute = $false; $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true; $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
    $info.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + $Launcher + '" -Project "' + $stdinProject + '"'
    $proc = [Diagnostics.Process]::Start($info); $stdout = $proc.StandardOutput.ReadToEndAsync(); $stderr = $proc.StandardError.ReadToEndAsync()
    $stdinBytes = $utf8.GetBytes($tricky); $proc.StandardInput.BaseStream.Write($stdinBytes, 0, $stdinBytes.Length); $proc.StandardInput.Close()
    Assert ($proc.WaitForExit(30000) -and $proc.ExitCode -eq 0) 'Stdin run succeeds'
    Assert ((Read-Args $stdinProject)[6] -ceq ('--print=' + $tricky + $rules)) 'UTF-8 stdin prompt intact'
    $proc.Dispose()
    $both = Run-Case 'both' 'done' @{ Prompt = 'x'; PromptFile = $promptFile }
    Assert ($both.ExitCode -eq 1 -and $both.Record.status -eq 'failed' -and $null -eq $both.Args -and $both.Lines[1] -ceq 'Use only one of -Prompt and -PromptFile.') '-Prompt and -PromptFile are mutually exclusive'
    $blank = Run-Case 'blank' 'done' @{ Prompt = " `n " }
    Assert ($blank.ExitCode -eq 1 -and $null -eq $blank.Args -and $blank.Text.Contains('Prompt is empty.')) 'Empty prompt refused'

    # Failure, print timeout and missing result.
    $fail = Run-Case 'fail' 'fail' @{ Prompt = 'x' }
    Assert ($fail.ExitCode -eq 1 -and $fail.Record.status -eq 'failed' -and $fail.Record.exit_code -eq 1 -and $fail.Record.error -ceq 'invalid model selection: fake') 'Failed result recorded with result.error'
    Assert ($fail.Lines[0] -cmatch ' failed conv=- \d+\.\d+s in=0\.0k cached=0% out=0\.0k$' -and $fail.Lines[1] -ceq 'invalid model selection: fake' -and $fail.Lines.Count -eq 2) 'Failure output shows result.error'
    $noError = Run-Case 'failnoerr' 'failnoerr' @{ Prompt = 'x' }
    Assert ($noError.ExitCode -eq 1 -and $noError.Record.status -eq 'failed' -and $noError.Record.exit_code -eq 2 -and $noError.Lines[1] -ceq 'last stderr line') 'Failure without a result shows the last stderr line'
    $printTimeout = Run-Case 'ptimeout' 'ptimeout' @{ Prompt = 'x'; TimeoutMin = 5 }
    $at = Index-Of $printTimeout.Args '--print-timeout'
    Assert ($at -gt 0 -and $printTimeout.Args[$at + 1] -ceq '300s') 'TimeoutMin 5 passes --print-timeout 300s'
    Assert ($printTimeout.ExitCode -eq 1 -and $printTimeout.Record.status -eq 'timeout' -and $printTimeout.Record.exit_code -eq 3 -and $printTimeout.Record.finished_reason -eq 'print_timeout') 'print_timeout maps to timeout'
    Assert ($printTimeout.Lines[0] -cmatch (' timeout conv=' + $conversation + ' \d+\.\d+s in=5\.0k cached=0% out=0\.1k$') -and $printTimeout.Lines[1].StartsWith('print timeout after 2s', [StringComparison]::Ordinal) -and $printTimeout.Lines[2].StartsWith('... (partial: ', [StringComparison]::Ordinal)) 'Timeout output shows the error and the partial file'
    Assert ([IO.File]::ReadAllText((Join-Path $printTimeout.Project ('.orchestra/runs/' + $printTimeout.Record.id + '.last.md')), $utf8) -ceq 'Partial answer') 'Partial response saved'
    $noResult = Run-Case 'nores' 'nores' @{ Prompt = 'x' }
    Assert ($noResult.ExitCode -eq 1 -and $noResult.Record.status -eq 'failed' -and $noResult.Lines[1] -ceq 'agy exited with code 0 without a SUCCESS result.') 'Missing result event fails'
    Assert ([IO.File]::ReadAllText((Join-Path $noResult.Project ('.orchestra/runs/' + $noResult.Record.id + '.last.md')), $utf8) -ceq 'Hello world') 'Final text falls back to agent_response deltas'

    # Output cap and command-line limit.
    $long = Run-Case 'long' 'long' @{ Prompt = 'x' }
    Assert ($long.ExitCode -eq 0 -and $long.Lines.Count -eq 15 -and $long.Lines[-1].StartsWith('... (full: ', [StringComparison]::Ordinal)) 'Output capped at 15 lines'
    Assert (@($long.Lines[1..($long.Lines.Count - 2)] | Where-Object { $_.Length -gt 200 }).Count -eq 0) 'Message lines at most 200 characters'
    $huge = Run-Case 'huge' 'done' @{ Prompt = ('a' * 32000) }
    Assert ($huge.ExitCode -eq 1 -and $huge.Record.status -eq 'failed' -and $null -eq $huge.Args -and $huge.Text.Contains('Prompt too long for the Windows command line') -and $huge.Text.Contains('shorten the prompt')) 'Command line over 32000 characters refused before launch'
    $big = 'ab"c\ ' * 3500
    $bigCase = Run-Case 'big' 'done' @{ Prompt = $big }
    Assert ($bigCase.ExitCode -eq 0 -and $bigCase.Args[6] -ceq ('--print=' + $big + $rules)) 'Large prompt under the limit round-trips'

    # Binary lookup: ORCHESTRA_AGY, PATH, WinGet Links, and a clear error when missing.
    $missing = Run-Case 'missing-env' 'done' @{ Prompt = 'x' } -Environment @{ ORCHESTRA_AGY = (Join-Path $root 'nowhere\agy.exe') }
    Assert ($missing.ExitCode -eq 1 -and $missing.Record.status -eq 'failed' -and $missing.Text.Contains("Antigravity CLI 'agy' not found (ORCHESTRA_AGY=")) 'Missing ORCHESTRA_AGY target reported'
    $emptyBin = Join-Path $root 'empty bin'; [void][IO.Directory]::CreateDirectory($emptyBin)
    $restricted = $emptyBin + ';' + (Join-Path $env:SystemRoot 'System32') + ';' + $PSHOME
    $savedPath = $env:PATH; $env:PATH = $restricted
    try { $leak = Get-Command agy -ErrorAction SilentlyContinue } finally { $env:PATH = $savedPath }
    Assert ($null -eq $leak) 'Restricted PATH hides any real agy'
    $emptyLocal = Join-Path $root 'empty local'; [void][IO.Directory]::CreateDirectory($emptyLocal)
    $notFound = Run-Case 'missing-path' 'done' @{ Prompt = 'x' } -Environment @{ ORCHESTRA_AGY = $null; PATH = $restricted; LOCALAPPDATA = $emptyLocal }
    Assert ($notFound.ExitCode -eq 1 -and $null -eq $notFound.Args -and $notFound.Text.Contains("Antigravity CLI 'agy' not found") -and $notFound.Text.Contains('winget install Google.AntigravityCLI')) 'Missing binary error names the winget package'
    $pathBin = Join-Path $root 'path bin'; [void][IO.Directory]::CreateDirectory($pathBin); Copy-Item -LiteralPath $fake -Destination (Join-Path $pathBin 'agy.exe')
    $viaPath = Run-Case 'via-path' 'done' @{ Prompt = 'x' } -Environment @{ ORCHESTRA_AGY = $null; PATH = ($pathBin + ';' + $restricted); LOCALAPPDATA = $emptyLocal }
    Assert ($viaPath.ExitCode -eq 0 -and $viaPath.Args[1] -ceq 'gemini-4-neon-medium') 'agy found on PATH'
    $local = Join-Path $root 'local'; $links = Join-Path $local 'Microsoft\WinGet\Links'; [void][IO.Directory]::CreateDirectory($links)
    Copy-Item -LiteralPath $fake -Destination (Join-Path $links 'agy.exe')
    $viaLinks = Run-Case 'via-links' 'done' @{ Prompt = 'x' } -Environment @{ ORCHESTRA_AGY = $null; PATH = $restricted; LOCALAPPDATA = $local }
    Assert ($viaLinks.ExitCode -eq 0 -and $viaLinks.Args[1] -ceq 'gemini-4-neon-medium') 'agy found in %LOCALAPPDATA%\Microsoft\WinGet\Links'
    $shim = Join-Path $root 'agy.cmd'; [IO.File]::WriteAllText($shim, '@echo shim must not run', $utf8)
    $shimCase = Run-Case 'shim' 'done' @{ Prompt = 'x' } -Environment @{ ORCHESTRA_AGY = $shim }
    Assert ($shimCase.ExitCode -eq 1 -and $shimCase.Text.Contains('ORCHESTRA_AGY must point to agy.exe')) 'Script shims refused'
    $noProject = Run-Case 'no-project' 'done' @{ Prompt = 'x'; Project = (Join-Path $root 'no such dir') }
    Assert ($noProject.ExitCode -eq 1 -and $noProject.Text.Contains('Project must be an existing directory')) 'Missing project refused'

    # Lingering descendant after a successful run: drained, then killed.
    Assert ($linger.Process.WaitForExit(60000)) 'Linger run exits'
    $lingerRecord = Read-Record $linger.Project
    Assert ($linger.Process.ExitCode -eq 0 -and $lingerRecord.status -eq 'done' -and $lingerRecord.seconds -ge 5 -and $lingerRecord.seconds -lt 30) 'Run finishes when a descendant holds the output pipes'
    Assert (Test-Gone $linger.Project 'child.pid') 'Lingering descendant killed'

    # Backstop: the fake ignores --print-timeout and hangs; the runner kills the tree at TimeoutMin*60 + 60 seconds.
    Assert ($hang.Process.WaitForExit(150000)) 'Backstop run exits'
    $hangRecord = Read-Record $hang.Project; $hangLines = @($hang.Out.Result -split '\r?\n' | Where-Object { $_ })
    $hangArgs = Read-Args $hang.Project; $at = Index-Of $hangArgs '--print-timeout'
    Assert ($at -gt 0 -and $hangArgs[$at + 1] -ceq '2s') 'TimeoutMin 0.02 passes --print-timeout 2s'
    Assert ($hang.Process.ExitCode -eq 1 -and $hangRecord.status -eq 'timeout' -and $hangRecord.exit_code -eq 124 -and $hangRecord.error -match '^Backstop: killed the agy process tree') 'Backstop maps to timeout'
    Assert ($hangRecord.seconds -ge 61 -and $hangRecord.seconds -lt 90) "Backstop fires at TimeoutMin*60 + 60 seconds (took $($hangRecord.seconds)s)"
    Assert ($hangLines[0] -cmatch (' timeout conv=' + $conversation + ' ') -and $hangLines[1].StartsWith('Backstop: ', [StringComparison]::Ordinal) -and $hangLines.Count -le 15) 'Backstop output'
    Assert ((Test-Gone $hang.Project 'agy.pid') -and (Test-Gone $hang.Project 'child.pid')) 'Backstop leaves no surviving process'

    'PASS: ' + $script:checks + ' checks; done/efforts/neon-only/resume/argv/prompt sources/failure/timeouts/backstop/output/lookup; fixture=' + $root
} finally {
    foreach ($background in @($hang, $linger)) { if ($background -and -not $background.Process.HasExited) { $background.Process.Kill() } }
    $env:ORCHESTRA_AGY = $savedAgy; $env:AGY_RUN_TEST_MODE = $savedMode
}
