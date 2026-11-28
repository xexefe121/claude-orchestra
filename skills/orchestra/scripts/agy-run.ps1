# Runs one task on Gemini 4 Neon through the official Antigravity CLI (agy) and prints a compact result.
# Neon only: there is no -Model parameter and no environment variable that picks a model. The model is
# built from the validated -Effort alone, checked against the Neon pattern before launch, and checked again
# against the model agy reports in its init event (a mismatch stops the whole process tree).
[CmdletBinding()]
param(
    [string]$Project = (Get-Location).Path, [string]$Prompt, [string]$PromptFile,
    [ValidateSet('low', 'medium', 'high', 'xhigh')][string]$Effort = 'medium',
    [ValidateRange(0, [double]::MaxValue)][double]$TimeoutMin = 0,
    [string]$Resume
)
$ErrorActionPreference = 'Stop'
$utf8 = New-Object Text.UTF8Encoding($false)
$invariant = [Globalization.CultureInfo]::InvariantCulture
# \z, not $: in .NET, $ also matches just before a final newline.
$neonPattern = '^gemini-4-neon-(low|medium|high|xhigh)\z'
$commandLineLimit = 32000     # Windows command lines are limited to 32767 characters.
$backstopGraceSec = 60        # Seconds past -TimeoutMin before the runner kills the process tree itself.
$drainGraceSec = 5            # Seconds to wait for output pipes after agy exits; leftover descendants are then killed.
$maxPrintTimeoutSec = [double]9e9  # Go durations overflow just above 9.2e9 seconds.
$rules = @(
    'Shell commands run in Windows PowerShell 5.1: no `&&` or `||`; chain commands with `;`.',
    'Keep tool and command output small: read line ranges or filter; never print whole large files or logs.',
    'Touch only what the task needs. Never run git commands that change history (commit, push, reset, rebase, checkout of other branches, stash) unless the task above says so.',
    'Never add AI attribution anywhere: no Co-Authored-By trailers and no "Generated with" lines in commits, pull requests, code, or docs.',
    'Use browser tools only when the task is about a web page.',
    'If blocked, stop and say exactly what is missing.',
    'Final message under 300 words: files changed, commands run with results, open risks.'
)
function Quote-Argument([string]$Value) {
    # MSVC / CommandLineToArgvW rules: wrap in quotes, escape quotes as \", and double every run of
    # backslashes that precedes a quote or the closing quote.
    if ($Value.Length -gt 0 -and $Value -notmatch '[\s"]') { return $Value }
    return '"' + ($Value -replace '(\\*)"', '$1$1\"' -replace '(\\+)\z', '$1$1') + '"'
}
function Format-Line([string]$Text) {
    $flat = ($Text -replace '\s+', ' ').Trim(); return $flat.Substring(0, [Math]::Min(200, $flat.Length))
}
function Find-Agy {
    $override = $env:ORCHESTRA_AGY; $found = $null
    if ($override) {
        if ([IO.File]::Exists($override)) { $found = [IO.Path]::GetFullPath($override) }
        elseif (-not [IO.Path]::IsPathRooted($override)) {
            $found = Get-Command $override -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
        }
    } else {
        $found = Get-Command agy -CommandType Application -ErrorAction SilentlyContinue | Where-Object { $_.Extension -eq '.exe' } | Select-Object -First 1 -ExpandProperty Source
        if (-not $found -and $env:LOCALAPPDATA) {
            $links = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links\agy.exe'; if ([IO.File]::Exists($links)) { $found = $links }
        }
    }
    if (-not $found) {
        $where = ''; if ($override) { $where = " (ORCHESTRA_AGY=$override)" }
        throw "Antigravity CLI 'agy' not found$where; install it with: winget install Google.AntigravityCLI, or set ORCHESTRA_AGY to its full path."
    }
    # A .cmd or .ps1 shim would re-parse the arguments, so the prompt could run as shell commands.
    if ([IO.Path]::GetExtension($found) -ne '.exe') { throw "ORCHESTRA_AGY must point to agy.exe, not $([IO.Path]::GetFileName($found)); script shims cannot carry the prompt safely." }
    return $found
}
function Assert-Neon([string[]]$Arguments) {
    # Refuse any command line that does not select exactly one Gemini 4 Neon model. The last token is the prompt.
    $flags = @($Arguments[0..($Arguments.Count - 2)])
    $models = @(for ($i = 0; $i -lt $flags.Count - 1; $i++) { if ($flags[$i] -ceq '--model') { $flags[$i + 1] } })
    $stray = @($flags | Where-Object { $_ -like '--model=*' -or $_ -clike '-m*' -or $_ -clike '-p*' -or $_ -like '--print=*' })
    if ($models.Count -ne 1 -or $stray.Count -gt 0 -or $models[0] -cnotmatch $neonPattern -or -not $Arguments[-1].StartsWith('--print=', [StringComparison]::Ordinal)) {
        throw "Neon-only guard: refusing to run. agy-run only runs gemini-4-neon-low|medium|high|xhigh."
    }
}
function Initialize-WorkerJob {
    if ('AgyRunJob' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text;
public sealed class AgyRunJob : IDisposable {
    public Process Process;
    public AnonymousPipeServerStream Input, Output, Error;
    private IntPtr job;
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] private struct Startup {
        public int cb; public string reserved, desktop, title;
        public uint x, y, xSize, ySize, xChars, yChars, fill, flags;
        public ushort show, reservedSize; public IntPtr reservedData, stdin, stdout, stderr;
    }
    [StructLayout(LayoutKind.Sequential)] private struct ProcessInfo { public IntPtr process, thread; public uint pid, tid; }
    [StructLayout(LayoutKind.Sequential)] private struct BasicLimit {
        public long processTime, jobTime; public uint flags;
        public UIntPtr minWorkingSet, maxWorkingSet; public uint activeProcesses;
        public UIntPtr affinity; public uint priority, scheduling;
    }
    [StructLayout(LayoutKind.Sequential)] private struct IoCounters { public ulong readOps, writeOps, otherOps, readBytes, writeBytes, otherBytes; }
    [StructLayout(LayoutKind.Sequential)] private struct ExtendedLimit {
        public BasicLimit basic; public IoCounters io; public UIntPtr processMemory, jobMemory, peakProcessMemory, peakJobMemory;
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] private static extern bool CreateProcess(string app,
        StringBuilder command, IntPtr processAttrs, IntPtr threadAttrs, bool inherit, uint flags, IntPtr environment,
        string cwd, ref Startup startup, out ProcessInfo info);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] private static extern IntPtr CreateJobObject(IntPtr attrs, string name);
    [DllImport("kernel32.dll", SetLastError=true)] private static extern bool SetInformationJobObject(IntPtr job, int type, ref ExtendedLimit limits, uint size);
    [DllImport("kernel32.dll", SetLastError=true)] private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll", SetLastError=true)] private static extern bool TerminateJobObject(IntPtr job, uint exitCode);
    [DllImport("kernel32.dll", SetLastError=true)] private static extern bool TerminateProcess(IntPtr process, uint exitCode);
    [DllImport("kernel32.dll", SetLastError=true)] private static extern uint ResumeThread(IntPtr thread);
    [DllImport("kernel32.dll")] private static extern bool CloseHandle(IntPtr handle);
    private static void Check(bool okay) { if (!okay) throw new Win32Exception(Marshal.GetLastWin32Error()); }
    public static AgyRunJob Start(string exe, string commandLine, string cwd) {
        var child = new AgyRunJob(); var info = new ProcessInfo();
        try {
            child.job = CreateJobObject(IntPtr.Zero, null); Check(child.job != IntPtr.Zero);
            var limits = new ExtendedLimit(); limits.basic.flags = 0x2000; // KILL_ON_JOB_CLOSE
            Check(SetInformationJobObject(child.job, 9, ref limits, (uint)Marshal.SizeOf(limits)));
            child.Input = new AnonymousPipeServerStream(PipeDirection.Out, HandleInheritability.Inheritable);
            child.Output = new AnonymousPipeServerStream(PipeDirection.In, HandleInheritability.Inheritable);
            child.Error = new AnonymousPipeServerStream(PipeDirection.In, HandleInheritability.Inheritable);
            var startup = new Startup(); startup.cb = Marshal.SizeOf(startup); startup.flags = 0x100;
            startup.stdin = new IntPtr(long.Parse(child.Input.GetClientHandleAsString()));
            startup.stdout = new IntPtr(long.Parse(child.Output.GetClientHandleAsString()));
            startup.stderr = new IntPtr(long.Parse(child.Error.GetClientHandleAsString()));
            // Assign while suspended so even immediate descendants inherit the job.
            Check(CreateProcess(exe, new StringBuilder(commandLine), IntPtr.Zero, IntPtr.Zero, true,
                0x08000004, IntPtr.Zero, cwd, ref startup, out info));
            Check(AssignProcessToJobObject(child.job, info.process));
            child.Process = Process.GetProcessById((int)info.pid); child.Process.Handle.ToInt64();
            child.Input.DisposeLocalCopyOfClientHandle(); child.Output.DisposeLocalCopyOfClientHandle(); child.Error.DisposeLocalCopyOfClientHandle();
            if (ResumeThread(info.thread) == uint.MaxValue) throw new Win32Exception(Marshal.GetLastWin32Error());
            return child;
        } catch { if (info.process != IntPtr.Zero) TerminateProcess(info.process, 1); child.Dispose(); throw; }
        finally { if (info.thread != IntPtr.Zero) CloseHandle(info.thread); if (info.process != IntPtr.Zero) CloseHandle(info.process); }
    }
    public void Kill() { Check(TerminateJobObject(job, 124)); }
    public void Dispose() {
        if (job != IntPtr.Zero) { CloseHandle(job); job = IntPtr.Zero; }
        if (Input != null) Input.Dispose(); if (Output != null) Output.Dispose(); if (Error != null) Error.Dispose();
        if (Process != null) Process.Dispose();
    }
}
'@
}
function Stop-Worker {
    $child.Kill()
    if (-not $child.Process.WaitForExit(5000)) { throw 'agy did not exit after job termination.' }
    if (-not [Threading.Tasks.Task]::WaitAll([Threading.Tasks.Task[]]@($outTask, $errTask), 5000)) { throw 'agy output streams did not close after job termination.' }
}
$id = 'agy-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 4)
$effortName = $Effort.ToLowerInvariant()
# Neon only: the model comes from the validated effort and nothing else.
$model = 'gemini-4-neon-' + $effortName
# input_tokens includes cached reads, as in codex-run; agy reports cache_read_tokens apart from input_tokens.
$record = [ordered]@{ id = $id; worker = 'agy'; status = 'failed'; conversation_id = $null; resume = $null; model = $null;
    effort = $effortName; project = $null; seconds = 0; input_tokens = 0L; cached_input_tokens = 0L; output_tokens = 0L;
    thinking_tokens = 0L; prompt_chars = 0; exit_code = 1; finished_reason = $null; error = $null;
    started = [DateTime]::UtcNow.ToString('o'); finished = $null }
if ($Resume) { $record.resume = $Resume; $record.conversation_id = $Resume }
$child = $null; $outFile = $null; $errFile = $null; $peek = $null; $timer = $null; $base = $null
$failure = $null; $guard = $null; $killed = $false; $drained = $false
try {
    if (-not (Test-Path -LiteralPath $Project -PathType Container)) { throw "Project must be an existing directory: $Project" }
    $Project = (Resolve-Path -LiteralPath $Project).ProviderPath; $record.project = $Project
    $folder = Join-Path $Project '.orchestra'; [void][IO.Directory]::CreateDirectory((Join-Path $folder 'runs'))
    $ignore = Join-Path $folder '.gitignore'; if (-not [IO.File]::Exists($ignore)) { [IO.File]::WriteAllText($ignore, "*`n", $utf8) }
    $base = Join-Path $folder "runs\$id"
    [IO.File]::WriteAllText("$base.last.md", '', $utf8)
    [IO.File]::WriteAllText("$base.jsonl", '', $utf8); [IO.File]::WriteAllText("$base.err.log", '', $utf8)
    # Neon only: checked before anything else is read, so a refused model is never recorded or launched.
    if ($model -cnotmatch $neonPattern) { throw "Neon-only guard: refusing to run model '$model'. agy-run only runs gemini-4-neon-low|medium|high|xhigh." }
    $record.model = $model
    if ($PSBoundParameters.ContainsKey('Prompt') -and $PSBoundParameters.ContainsKey('PromptFile')) { throw 'Use only one of -Prompt and -PromptFile.' }
    if ($PromptFile) { $Prompt = [IO.File]::ReadAllText((Resolve-Path -LiteralPath $PromptFile).ProviderPath, $utf8) }
    elseif (-not $PSBoundParameters.ContainsKey('Prompt')) { [Console]::InputEncoding = $utf8; $Prompt = [Console]::In.ReadToEnd() }
    if ($Prompt.Length -gt 0 -and $Prompt[0] -eq [char]0xFEFF) { $Prompt = $Prompt.Substring(1) }
    if ([string]::IsNullOrWhiteSpace($Prompt)) { throw 'Prompt is empty.' }
    if ($Prompt.Contains([string][char]0)) { throw 'Prompt contains a NUL character, which cannot be passed on a command line.' }
    $record.prompt_chars = $Prompt.Length
    # Conversation ids are UUIDs; refusing a leading "-" keeps the id from being read as another agy flag.
    if ($Resume -and $Resume -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\z') { throw "-Resume must be an agy conversation id (letters, digits, '.', '_', ':' or '-', not starting with '-')." }
    $arguments = @('--model', $model, '--output-format', 'stream-json', '--dangerously-skip-permissions', '--disable-slash-commands')
    if ($Resume) { $arguments += @('--conversation', $Resume) }
    # TimeoutMin 0 (the default) means no timeout; a positive value is an opt-in deadline with no upper cap.
    if ($TimeoutMin -gt 0) {
        $printSec = [long][Math]::Min($maxPrintTimeoutSec, [Math]::Max(1.0, [Math]::Ceiling([Math]::Round($TimeoutMin * 60, 3))))
        $arguments += @('--print-timeout', ($printSec.ToString($invariant) + 's'))
    }
    # One token, so a prompt that starts with "-" is never read as a flag or as -p's missing value.
    $arguments += '--print=' + $Prompt + "`n`n" + ($rules -join "`n")
    Assert-Neon $arguments
    $exe = Find-Agy
    $commandLine = (Quote-Argument $exe) + ' ' + (($arguments | ForEach-Object { Quote-Argument $_ }) -join ' ')
    if ($commandLine.Length -gt $commandLineLimit) {
        throw ("Prompt too long for the Windows command line ({0} characters, limit {1}); shorten the prompt or move details into a file the worker reads." -f $commandLine.Length, $commandLineLimit)
    }
    Initialize-WorkerJob
    $timer = [Diagnostics.Stopwatch]::StartNew(); $child = [AgyRunJob]::Start($exe, $commandLine, $Project)
    $child.Input.Dispose()  # agy gets no stdin data and an immediate end of input.
    # Unbuffered and shared, so the init event can be read while agy is still running.
    $outFile = New-Object IO.FileStream("$base.jsonl", [IO.FileMode]::Create, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite, 1)
    $errFile = [IO.File]::Create("$base.err.log")
    $outTask = $child.Output.CopyToAsync($outFile); $errTask = $child.Error.CopyToAsync($errFile)
    $peek = New-Object IO.StreamReader((New-Object IO.FileStream("$base.jsonl", [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)), $utf8)
    $pending = ''; $initChecked = $false; $exitedAt = $null; $backstopSec = $TimeoutMin * 60 + $backstopGraceSec
    :watch while ($true) {
        if (-not $initChecked) {
            $pending += $peek.ReadToEnd()
            while (-not $initChecked -and ($cut = $pending.IndexOf("`n")) -ge 0) {
                $line = $pending.Substring(0, $cut); $pending = $pending.Substring($cut + 1)
                try { $item = ConvertFrom-Json $line } catch { continue }
                if ($item.event -eq 'result') { $initChecked = $true }
                elseif ($item.event -eq 'init') {
                    $initChecked = $true; $reported = [string]$item.init.model
                    if ($reported -and $reported -cne $model) {
                        $guard = "Neon-only guard: agy reported model '$reported' instead of $model; killed the agy process tree."
                        Stop-Worker; break watch
                    }
                }
            }
            if ($pending.Length -gt 1048576) { $initChecked = $true }
        }
        $exited = $child.Process.WaitForExit(50)
        if ($exited -and $outTask.IsCompleted -and $errTask.IsCompleted) { break }
        if ($TimeoutMin -gt 0 -and $timer.Elapsed.TotalSeconds -ge $backstopSec) { $killed = $true; Stop-Worker; break }
        if ($exited) {
            if ($null -eq $exitedAt) { $exitedAt = $timer.Elapsed.TotalSeconds }
            # agy is done; a descendant still holds its output pipes.
            if ($timer.Elapsed.TotalSeconds - $exitedAt -ge $drainGraceSec) { $drained = $true; Stop-Worker; break }
            [Threading.Thread]::Sleep(50)
        }
    }
    [void]$outTask.GetAwaiter().GetResult(); [void]$errTask.GetAwaiter().GetResult()
    $record.exit_code = $child.Process.ExitCode
    if ($killed) { $record.exit_code = 124 }
} catch {
    $failure = $_.Exception.Message
} finally {
    if ($child) { $child.Dispose() }; if ($outFile) { $outFile.Dispose() }; if ($errFile) { $errFile.Dispose() }; if ($peek) { $peek.Dispose() }
    if ($timer) { $timer.Stop(); $record.seconds = [Math]::Round($timer.Elapsed.TotalSeconds, 1) }
}
if ($guard) { $failure = $guard }
if ($killed -and -not $failure) {
    $failure = 'Backstop: killed the agy process tree after {0}s (-TimeoutMin plus {1}s).' -f $record.seconds.ToString('0.0', $invariant), $backstopGraceSec
}
$status = 'failed'; $reason = $failure; $text = ''
if ($base) {
    $result = $null; $deltas = New-Object Text.StringBuilder; $reported = $null
    foreach ($line in [IO.File]::ReadLines("$base.jsonl", $utf8)) {
        try { $item = ConvertFrom-Json $line } catch { continue }  # agy may print plain text lines between events.
        $found = $null
        if ($item.event -eq 'init') { $found = $item.conversation_id; if (-not $found) { $found = $item.init.conversation_id }; $reported = [string]$item.init.model }
        elseif ($item.event -eq 'step_update' -and $item.step_update.step_type -eq 'agent_response' -and $item.step_update.text_delta -is [string]) { [void]$deltas.Append($item.step_update.text_delta) }
        elseif ($item.event -eq 'result' -and $item.result) { $result = $item.result; $found = $result.conversation_id }
        if ($found -is [string] -and $found) { $record.conversation_id = $found }
    }
    if ($reported -and $reported -cne $model -and -not $failure) { $failure = "Neon-only guard: agy reported model '$reported' instead of $model." }
    if ($result -and $result.usage) {
        $cachedTokens = [long]$result.usage.cache_read_tokens
        $record.input_tokens = [long]$result.usage.input_tokens + $cachedTokens; $record.cached_input_tokens = $cachedTokens
        $record.output_tokens = [long]$result.usage.output_tokens; $record.thinking_tokens = [long]$result.usage.thinking_tokens
    }
    if ($result -and $result.finished_reason -is [string]) { $record.finished_reason = $result.finished_reason }
    if ($result -and $result.response -is [string] -and $result.response) { $text = $result.response } else { $text = $deltas.ToString() }
    [IO.File]::WriteAllText("$base.last.md", $text, $utf8)
    if ($killed -or $record.finished_reason -eq 'print_timeout') { $status = 'timeout' }
    elseif (-not $failure -and $record.exit_code -eq 0 -and $result -and $result.status -eq 'SUCCESS') { $status = 'done' }
    if ($status -ne 'done') {
        $reason = $failure
        if (-not $reason -and $result -and $result.error -is [string]) { $reason = $result.error.Trim() }
        if (-not $reason) { $reason = @([IO.File]::ReadAllLines("$base.err.log", $utf8) | Where-Object { $_.Trim() } | Select-Object -Last 1) -join '' }
        if (-not $reason) { $reason = "agy exited with code $($record.exit_code) without a SUCCESS result." }
    }
    if ($failure) { [IO.File]::AppendAllText("$base.err.log", $failure + "`n", $utf8) }
    if ($drained) { [IO.File]::AppendAllText("$base.err.log", "agy-run: agy exited but a descendant kept its output open; killed it after ${drainGraceSec}s.`n", $utf8) }
}
$record.status = $status; if ($status -ne 'done' -and $reason) { $record.error = $reason.Trim() }
if ($base) { $record.finished = [DateTime]::UtcNow.ToString('o'); [IO.File]::WriteAllText("$base.json", ($record | ConvertTo-Json), $utf8) }
$cached = 0; if ($record.input_tokens -gt 0) { $cached = [Math]::Round(100 * $record.cached_input_tokens / $record.input_tokens) }
$conversation = [string]$record.conversation_id -replace '\s', ''; if (-not $conversation) { $conversation = '-' }
Write-Output ('[agy-run] {0} {1} conv={2} {3}s in={4}k cached={5}% out={6}k' -f $id, $status, $conversation,
    $record.seconds.ToString('0.0', $invariant), ($record.input_tokens / 1000).ToString('0.0', $invariant), $cached, ($record.output_tokens / 1000).ToString('0.0', $invariant))
if ($status -eq 'done') {
    $lines = @(); if ($text) { $lines = @(($text -replace '\r?\n\z', '') -split '\r?\n') }
    $truncated = $lines.Count -gt 13
    foreach ($line in ($lines | Select-Object -First 13)) { if ($line.Length -gt 200) { $truncated = $true }; $line.Substring(0, [Math]::Min(200, $line.Length)) }
    if ($truncated) { Write-Output "... (full: $base.last.md)" }
    exit 0
}
if ($reason) { Write-Output (Format-Line $reason) }
if ($base -and $status -eq 'timeout' -and $text.Trim()) { Write-Output "... (partial: $base.last.md)" }
exit 1
