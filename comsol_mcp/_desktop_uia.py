"""Late-bound Windows UI Automation gateway.

The helper is a fixed PowerShell/.NET UIA client launched without a shell.
Request data travels only as strict JSON on stdin; registered Java source is
placed in an observed UIA ValuePattern and never interpolated into a command.
This module does not send global keyboard/mouse input.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any, Callable, Mapping

from ._desktop_service import DesktopOperationError, WindowIdentity
from ._desktop_selector_profile import validate_uia_properties
from ._windows_system import windows_system_executable


_MAX_REQUEST_BYTES = 1024 * 1024
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_SOURCE_BYTES = 512 * 1024
_MAX_COMMAND_UNITS_WITH_NUL = 32767
_POWERSHELL = r'''$ErrorActionPreference = 'Stop'
$utf8 = [System.Text.UTF8Encoding]::new($false, $true)
$raw = [System.IO.StreamReader]::new([Console]::OpenStandardInput(), $utf8, $false).ReadToEnd()
$r = ConvertFrom-Json -InputObject $raw -ErrorAction Stop
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$identityType = @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public sealed class ComsolDesktopTargetProcessPin : IDisposable {
    private const uint PROCESS_QUERY_LIMITED_INFORMATION = 0x1000;
    private const uint SYNCHRONIZE = 0x00100000;
    private const uint TOKEN_QUERY = 0x0008;
    private const int TokenUser = 1;
    private IntPtr process = IntPtr.Zero;
    private readonly uint processId;
    private readonly string expectedBirth;
    private readonly string expectedSid;
    private readonly uint expectedSession;

    [StructLayout(LayoutKind.Sequential)] private struct FILETIME { public uint Low; public uint High; }
    [DllImport("kernel32.dll", SetLastError=true)] private static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
    [DllImport("kernel32.dll", SetLastError=true)] private static extern bool GetProcessTimes(IntPtr process, out FILETIME creation, out FILETIME exit, out FILETIME kernel, out FILETIME user);
    [DllImport("kernel32.dll", SetLastError=true)] private static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);
    // GetWindowThreadProcessId is a user32 API returning the thread ID as a
    // DWORD (zero means failure); BOOL marshaling here makes valid HWNDs look
    // like a boolean success value and also changes the native declaration.
    [DllImport("user32.dll", SetLastError=true)] private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("kernel32.dll", SetLastError=true)] private static extern bool ProcessIdToSessionId(uint pid, out uint session);
    [DllImport("advapi32.dll", SetLastError=true)] private static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);
    [DllImport("advapi32.dll", SetLastError=true)] private static extern bool GetTokenInformation(IntPtr token, int infoClass, IntPtr info, uint length, out uint returned);
    [DllImport("advapi32.dll", CharSet=CharSet.Unicode, SetLastError=true)] private static extern bool ConvertSidToStringSid(IntPtr sid, out IntPtr text);
    [DllImport("kernel32.dll")] private static extern IntPtr LocalFree(IntPtr memory);
    [DllImport("kernel32.dll", SetLastError=true)] private static extern bool CloseHandle(IntPtr handle);

    public ComsolDesktopTargetProcessPin(uint pid, string birth, string sid, uint session) {
        processId = pid; expectedBirth = birth; expectedSid = sid; expectedSession = session;
        process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, false, pid);
        if (process == IntPtr.Zero) throw new InvalidOperationException("UIA_PROCESS_OPEN_FAILED");
        try { AssertProcessIdentity(); }
        catch { Dispose(); throw; }
    }

    private void AssertProcessIdentity() {
        if (WaitForSingleObject(process, 0) != 0x00000102)
            throw new InvalidOperationException("UIA_PROCESS_TERMINATED");
        FILETIME creation, exit, kernel, user;
        if (!GetProcessTimes(process, out creation, out exit, out kernel, out user))
            throw new InvalidOperationException("UIA_PROCESS_BIRTH_UNAVAILABLE");
        long ticks = ((long)creation.High << 32) | creation.Low;
        // pywin32's FileTimeToSystemTime view is millisecond precision; retain
        // that exact identity encoding (six digits with three trailing zeros).
        ticks = (ticks / 10000L) * 10000L;
        string birth = DateTime.FromFileTimeUtc(ticks).ToString("yyyy-MM-dd'T'HH:mm:ss.fff'000Z'", System.Globalization.CultureInfo.InvariantCulture);
        if (!String.Equals("UTC:" + birth, expectedBirth, StringComparison.Ordinal))
            throw new InvalidOperationException("UIA_PROCESS_BIRTH_MISMATCH");
        uint session;
        if (!ProcessIdToSessionId(processId, out session) || session != expectedSession)
            throw new InvalidOperationException("UIA_PROCESS_SESSION_MISMATCH");
        IntPtr token = IntPtr.Zero;
        IntPtr buffer = IntPtr.Zero;
        IntPtr sidText = IntPtr.Zero;
        try {
            if (!OpenProcessToken(process, TOKEN_QUERY, out token)) throw new InvalidOperationException("UIA_PROCESS_TOKEN_UNAVAILABLE");
            uint needed;
            GetTokenInformation(token, TokenUser, IntPtr.Zero, 0, out needed);
            if (needed < IntPtr.Size || needed > 65536) throw new InvalidOperationException("UIA_PROCESS_TOKEN_SIZE_INVALID");
            buffer = Marshal.AllocHGlobal((int)needed);
            if (!GetTokenInformation(token, TokenUser, buffer, needed, out needed)) throw new InvalidOperationException("UIA_PROCESS_TOKEN_READ_FAILED");
            IntPtr sid = Marshal.ReadIntPtr(buffer);
            if (sid == IntPtr.Zero || !ConvertSidToStringSid(sid, out sidText)) throw new InvalidOperationException("UIA_PROCESS_SID_UNAVAILABLE");
            string actualSid = Marshal.PtrToStringUni(sidText);
            if (!String.Equals(actualSid, expectedSid, StringComparison.Ordinal)) throw new InvalidOperationException("UIA_PROCESS_LOGIN_MISMATCH");
        } finally {
            if (sidText != IntPtr.Zero) LocalFree(sidText);
            if (buffer != IntPtr.Zero) Marshal.FreeHGlobal(buffer);
            if (token != IntPtr.Zero) CloseHandle(token);
        }
    }

    public void AssertTarget(IntPtr hwnd) {
        AssertProcessIdentity();
        uint hwndPid;
        if (hwnd == IntPtr.Zero || GetWindowThreadProcessId(hwnd, out hwndPid) == 0 || hwndPid != processId)
            throw new InvalidOperationException("UIA_HWND_PROCESS_MISMATCH");
    }

    public void Dispose() {
        if (process != IntPtr.Zero) { CloseHandle(process); process = IntPtr.Zero; }
    }
}
'@
Add-Type -TypeDefinition $identityType -Language CSharp
# Subtree (not Descendants) so an exact selector may also match the pinned
# root Window itself; the pinned-PID and ControlType filters below still bind
# every candidate, including the root, to the observed process.
$scope = [System.Windows.Automation.TreeScope]::Subtree
$sessionMatch = [regex]::Match([string]$r.desktop_session_id, '^WTS:(0|[1-9][0-9]{0,9})$')
if (-not $sessionMatch.Success) { throw 'UIA_SESSION_IDENTITY_INVALID' }
$pin = [ComsolDesktopTargetProcessPin]::new([uint32]$r.process_id, [string]$r.process_birth,
    [string]$r.login_id, [uint32]$sessionMatch.Groups[1].Value)
try {
$windowHandle = [IntPtr]::new([Int64]$r.hwnd)
$pin.AssertTarget($windowHandle)
$window = [System.Windows.Automation.AutomationElement]::FromHandle($windowHandle)
if ($null -eq $window -or $window.Current.ProcessId -ne [int]$r.process_id) { throw 'UIA_WINDOW_PROCESS_MISMATCH' }
# Exact selector routes: a non-empty AutomationId (optionally with exact
# ClassName and Name), or an explicitly empty AutomationId pinned together
# with exact ClassName and Name.  ControlType and FrameworkId always apply.
# The flat ancestor properties match one single ancestor at or below the
# Find-Exact search root (the pinned window, or a Save Copy dialog root):
# the search root itself may qualify, nothing above it ever does, and a
# candidate equal to the search root has no qualifying ancestor at all.
# The walk is bounded to 24 hops; the exact ProcessId is verified for every
# walked element, including the search root itself.  RuntimeId identity is
# three-state: an element whose RuntimeId is missing, empty, or unreadable
# makes the whole ancestor check fail closed instead of proceeding above
# the root on an unknown identity.  Every comparison is ordinal and exact:
# the profile validator has already refused '*' and '?' wildcards, and no
# operator here is a pattern.
function Test-SameElement($left, $right) {
    try {
        $leftId = $left.GetRuntimeId()
        $rightId = $right.GetRuntimeId()
    } catch {
        return $null
    }
    if ($null -eq $leftId -or $null -eq $rightId -or $leftId.Length -eq 0 -or $rightId.Length -eq 0) { return $null }
    if ($leftId.Length -ne $rightId.Length) { return $false }
    for ($idPart = 0; $idPart -lt $leftId.Length; $idPart++) { if ($leftId[$idPart] -ne $rightId[$idPart]) { return $false } }
    return $true
}
function Test-AncestorMatch($element, $p, $expectedPid, $root) {
    $hasAncestorId = $p.PSObject.Properties.Name -contains 'ancestor_automation_id'
    $hasAncestorType = $p.PSObject.Properties.Name -contains 'ancestor_control_type_id'
    if (-not ($hasAncestorId -or $hasAncestorType)) { return $true }
    $candidateAtRoot = Test-SameElement $element $root
    if ($null -eq $candidateAtRoot -or $candidateAtRoot) { return $false }
    $walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
    $current = $element
    for ($depth = 0; $depth -lt 24; $depth++) {
        $current = $walker.GetParent($current)
        if ($null -eq $current) { return $false }
        $atRoot = Test-SameElement $current $root
        if ($null -eq $atRoot) { return $false }
        if ($current.Current.ProcessId -ne [int]$expectedPid) { return $false }
        $qualifies = $true
        if ($hasAncestorId -and [string]$current.Current.AutomationId -cne [string]$p.ancestor_automation_id) { $qualifies = $false }
        if ($qualifies -and $hasAncestorType -and $current.Current.ControlType.Id -ne [int]$p.ancestor_control_type_id) { $qualifies = $false }
        if ($qualifies) { return $true }
        if ($atRoot) { return $false }
    }
    return $false
}
function Find-Exact($root, $sel, $expectedPid) {
    $pin.AssertTarget($windowHandle)
    $p = $sel.properties
    $conditions = [System.Collections.Generic.List[System.Windows.Automation.Condition]]::new()
    $conditions.Add([System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::AutomationIdProperty, [string]$p.automation_id))
    $conditions.Add([System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::FrameworkIdProperty, [string]$p.framework_id))
    if ($p.PSObject.Properties.Name -contains 'name') { $conditions.Add([System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty, [string]$p.name)) }
    if ($p.PSObject.Properties.Name -contains 'class_name') { $conditions.Add([System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ClassNameProperty, [string]$p.class_name)) }
    $condition = [System.Windows.Automation.AndCondition]::new([System.Windows.Automation.Condition[]]$conditions.ToArray())
    $found = $root.FindAll($scope, $condition)
    $matches = [System.Collections.Generic.List[System.Windows.Automation.AutomationElement]]::new()
    for ($i = 0; $i -lt $found.Count; $i++) {
        $item = $found.Item($i)
        if ($item.Current.ProcessId -ne [int]$expectedPid -or $item.Current.ControlType.Id -ne [int]$p.control_type_id) { continue }
        if (-not (Test-AncestorMatch $item $p $expectedPid $root)) { continue }
        $matches.Add($item)
    }
    if ($matches.Count -ne 1) { throw ('UIA_SELECTOR_CARDINALITY:' + $sel.selector_id + ':' + $matches.Count) }
    return $matches[0]
}
function Read-Exact($element, $selector) {
    $pin.AssertTarget($windowHandle)
    $pattern = $null
    switch ([string]$selector.readback) {
        'name' { return [string]$element.Current.Name }
        'value' {
            if (-not $element.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$pattern)) { throw ('UIA_VALUE_PATTERN_UNAVAILABLE:' + $selector.selector_id) }
            return [string]$pattern.Current.Value
        }
        'text' {
            if (-not $element.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern, [ref]$pattern)) { throw ('UIA_TEXT_PATTERN_UNAVAILABLE:' + $selector.selector_id) }
            return [string]$pattern.DocumentRange.GetText(200001)
        }
        default { throw 'UIA_READBACK_UNSUPPORTED' }
    }
}
function Invoke-Exact($element, $selector) {
    $pin.AssertTarget($windowHandle)
    if ([string]$selector.pattern -eq 'selection') {
        $pattern = $null
        if (-not $element.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pattern)) { throw ('UIA_SELECTION_PATTERN_UNAVAILABLE:' + $selector.selector_id) }
        $pattern.Select()
        $pin.AssertTarget($windowHandle)
        return [bool]$pattern.Current.IsSelected
    } elseif ([string]$selector.pattern -eq 'invoke') {
        $pattern = $null
        if (-not $element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)) { throw ('UIA_INVOKE_PATTERN_UNAVAILABLE:' + $selector.selector_id) }
        $pattern.Invoke()
        $pin.AssertTarget($windowHandle)
        return $true
    } else { throw ('UIA_PROFILE_PATTERN_REJECTED:' + $selector.selector_id) }
}
function Invoke-Checked($element, $selector) {
    $confirmed = Invoke-Exact $element $selector
    if ($confirmed -isnot [bool] -or -not $confirmed) { throw 'UIA_ACTION_UNVERIFIED' }
}
function Set-Exact($element, $selector, $value) {
    $pin.AssertTarget($windowHandle)
    if ([string]$selector.pattern -ne 'value') { throw ('UIA_PROFILE_PATTERN_REJECTED:' + $selector.selector_id) }
    $pattern = $null
    if (-not $element.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$pattern)) { throw ('UIA_VALUE_PATTERN_UNAVAILABLE:' + $selector.selector_id) }
    $pattern.SetValue([string]$value)
    if ([string]$pattern.Current.Value -cne [string]$value) { throw ('UIA_VALUE_READBACK_MISMATCH:' + $selector.selector_id) }
    $pin.AssertTarget($windowHandle)
}
$result = $null
switch ([string]$r.action) {
    'read' {
        $sel = $r.selector
        $element = Find-Exact $window $sel $r.process_id
        $result = @{ value = (Read-Exact $element $sel); selector_id = $sel.selector_id }
    }
    'invoke' {
        $sel = $r.selector
        $element = Find-Exact $window $sel $r.process_id
        Invoke-Checked $element $sel
        $result = @{ invoked = $true; selector_id = $sel.selector_id }
    }
    'select' {
        $sel = $r.selector
        $element = Find-Exact $window $sel $r.process_id
        $selected = Invoke-Exact $element $sel
        $result = @{ selected = $selected; selector_id = $sel.selector_id; readback = (Read-Exact $element $sel) }
    }
    'set_value' {
        $sel = $r.selector
        $element = Find-Exact $window $sel $r.process_id
        Set-Exact $element $sel $r.value
        $sha = [Security.Cryptography.SHA256]::Create(); $hash = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes([string]$r.value)); $sha.Dispose()
        $result = @{ set = $true; selector_id = $sel.selector_id; value_sha256 = ([BitConverter]::ToString($hash).Replace('-', '').ToLowerInvariant()) }
    }
    'shell_execute' {
        if (-not $r.source -or [Text.Encoding]::UTF8.GetByteCount([string]$r.source) -gt 524288) { throw 'UIA_SOURCE_LIMIT' }
        $inputSel = $r.selectors.shell_input; $runSel = $r.selectors.shell_run
        $outputSel = $r.selectors.shell_output; $busySel = $r.selectors.shell_busy
        $inputElement = Find-Exact $window $inputSel $r.process_id
        $runElement = Find-Exact $window $runSel $r.process_id
        $outputElement = Find-Exact $window $outputSel $r.process_id
        $busyElement = Find-Exact $window $busySel $r.process_id
        $idle = [string]$busySel.states.idle; $busyValue = [string]$busySel.states.busy
        $beforeBusy = Read-Exact $busyElement $busySel
        if ($beforeBusy -cne $idle) { throw 'UIA_SHELL_NOT_IDLE' }
        $beforeOutput = Read-Exact $outputElement $outputSel
        Set-Exact $inputElement $inputSel ([string]$r.source)
        Invoke-Checked $runElement $runSel
        $deadline = [DateTime]::UtcNow.AddSeconds([int]$r.timeout_seconds)
        $busySeen = $false; $last = $beforeOutput; $stable = 0; $finalOutput = $beforeOutput
        while ([DateTime]::UtcNow -lt $deadline) {
            $pin.AssertTarget($windowHandle)
            Start-Sleep -Milliseconds 250
            $busyNow = Read-Exact (Find-Exact $window $busySel $r.process_id) $busySel
            if ($busyNow -ceq $busyValue) { $busySeen = $true; $stable = 0; continue }
            if ($busyNow -cne $idle) { throw 'UIA_SHELL_BUSY_STATE_UNRECOGNIZED' }
            $finalOutput = Read-Exact (Find-Exact $window $outputSel $r.process_id) $outputSel
            if ($finalOutput.Length -gt 200000) { throw 'UIA_SHELL_OUTPUT_LIMIT' }
            if ($finalOutput -ceq $last) { $stable++ } else { $stable = 0; $last = $finalOutput }
            if ($stable -ge 3 -and ($busySeen -or $finalOutput -cne $beforeOutput)) { break }
        }
        if ($stable -lt 3 -or (-not $busySeen -and $finalOutput -ceq $beforeOutput)) { throw 'UIA_SHELL_COMPLETION_UNVERIFIED' }
        $result = @{ executed = $true; output = $finalOutput; output_changed = ($finalOutput -cne $beforeOutput); busy_observed = $busySeen; source_sha256 = $r.source_sha256 }
    }
    'save_copy' {
        $saveCopy = Find-Exact $window $r.selectors.save_copy $r.process_id
        Invoke-Checked $saveCopy $r.selectors.save_copy
        $deadline = [DateTime]::UtcNow.AddSeconds(10)
        $dialog = $null; $pathElement = $null; $confirm = $null
        while ([DateTime]::UtcNow -lt $deadline -and $null -eq $pathElement) {
            $pin.AssertTarget($windowHandle)
            Start-Sleep -Milliseconds 200
            $root = [System.Windows.Automation.AutomationElement]::RootElement
            $condition = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ProcessIdProperty, [int]$r.process_id)
            $top = $root.FindAll([System.Windows.Automation.TreeScope]::Children, $condition)
            $candidates = [System.Collections.Generic.List[System.Windows.Automation.AutomationElement]]::new()
            for ($i = 0; $i -lt $top.Count; $i++) { try { $candidates.Add((Find-Exact $top.Item($i) $r.selectors.save_path $r.process_id)) } catch {} }
            if ($candidates.Count -gt 1) { throw 'UIA_SAVE_DIALOG_AMBIGUOUS' }
            if ($candidates.Count -eq 1) { $pathElement = $candidates[0] }
        }
        if ($null -eq $pathElement) { throw 'UIA_SAVE_DIALOG_NOT_FOUND' }
        Set-Exact $pathElement $r.selectors.save_path ([string]$r.destination)
        if (Test-Path -LiteralPath ([string]$r.destination)) { throw 'UIA_SAVE_DESTINATION_APPEARED' }
        $root = [System.Windows.Automation.AutomationElement]::RootElement
        $condition = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ProcessIdProperty, [int]$r.process_id)
        $top = $root.FindAll([System.Windows.Automation.TreeScope]::Children, $condition)
        $buttons = [System.Collections.Generic.List[System.Windows.Automation.AutomationElement]]::new()
        for ($i = 0; $i -lt $top.Count; $i++) { try { $buttons.Add((Find-Exact $top.Item($i) $r.selectors.save_confirm $r.process_id)) } catch {} }
        if ($buttons.Count -ne 1) { throw 'UIA_SAVE_CONFIRM_AMBIGUOUS' }
        Invoke-Checked $buttons[0] $r.selectors.save_confirm
        $result = @{ save_dialog_confirmed = $true; destination = [string]$r.destination }
    }
    default { throw 'UIA_ACTION_UNSUPPORTED' }
}
$pin.AssertTarget($windowHandle)
# Write one BOM-free UTF-8 object independently of the console code page.
$reply = $utf8.GetBytes((ConvertTo-Json -InputObject $result -Compress -Depth 8))
[Console]::OpenStandardOutput().Write($reply, 0, $reply.Length)
} finally {
    $pin.Dispose()
}
'''


def _run_powershell(request: Mapping[str, Any], *, timeout_s: float = 65.0) -> Mapping[str, Any]:
    if sys.platform != "win32":
        raise DesktopOperationError("UNSUPPORTED_PLATFORM", "Windows UI Automation is only available on Windows", safe_retry=True)
    raw = json.dumps(dict(request), ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > _MAX_REQUEST_BYTES:
        raise DesktopOperationError("UIA_REQUEST_LIMIT", "UI Automation request exceeds its fixed size limit", safe_retry=True)
    executable = windows_system_executable("WindowsPowerShell", "v1.0", "powershell.exe")
    # Only the fixed script follows -Command. Account for Windows argv quoting
    # and the terminating NUL before dispatching any UI action.
    command = [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL]
    if len(subprocess.list2cmdline(command).encode("utf-16-le")) // 2 + 1 > _MAX_COMMAND_UNITS_WITH_NUL:
        raise DesktopOperationError("UIA_COMMAND_LIMIT", "Windows UI Automation command exceeds the Windows command line limit")
    try:
        completed = subprocess.run(
            command,
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout_s,
            check=False, shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise DesktopOperationError("UIA_TIMEOUT", "Windows UI Automation gateway exceeded its bounded deadline", side_effect_started=True, safe_retry=False) from exc
    except OSError as exc:
        # A pipe error can occur after PowerShell has already issued the action.
        raise DesktopOperationError("UIA_UNAVAILABLE", "Windows UI Automation transport failed", side_effect_started=True, safe_retry=False) from exc
    if len(completed.stdout) > _MAX_RESPONSE_BYTES or len(completed.stderr) > 64 * 1024:
        raise DesktopOperationError("UIA_RESPONSE_LIMIT", "Windows UI Automation gateway returned oversized output", side_effect_started=True, safe_retry=False)
    if completed.returncode != 0:
        message = completed.stderr.decode("utf-8", errors="replace")[-2048:].strip()
        raise DesktopOperationError("UIA_ACTION_UNVERIFIED", f"Windows UI Automation did not verify the requested action ({message or 'no detail'})", side_effect_started=True, safe_retry=False)
    try:
        value = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DesktopOperationError("UIA_READBACK_UNKNOWN", "Windows UI Automation returned no strict JSON readback", side_effect_started=True, safe_retry=False) from exc
    if not isinstance(value, dict):
        raise DesktopOperationError("UIA_READBACK_UNKNOWN", "Windows UI Automation readback must be an object", side_effect_started=True, safe_retry=False)
    return value


class WindowsUIAutomationGateway:
    """Exact-process UIA gateway; ``runner`` is a software-test seam only."""

    def __init__(self, runner: Callable[..., Mapping[str, Any]] | None = None):
        self._runner = runner or _run_powershell

    @staticmethod
    def _base(identity: WindowIdentity) -> dict[str, Any]:
        if identity.platform != "windows" or not identity.native_window_id.startswith("HWND:"):
            raise DesktopOperationError("WINDOW_IDENTITY_REJECTED", "UIA requires a canonical observed Windows HWND", safe_retry=True)
        try:
            hwnd = int(identity.native_window_id.removeprefix("HWND:"), 16)
        except ValueError as exc:
            raise DesktopOperationError("WINDOW_IDENTITY_REJECTED", "UIA HWND is malformed", safe_retry=True) from exc
        if (hwnd <= 0 or type(identity.process_id) is not int or identity.process_id <= 0
                or not re.fullmatch(r"UTC:\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", identity.process_birth)
                or not re.fullmatch(r"S-1-(?:0|[1-9]\d*)(?:-(?:0|[1-9]\d*))+", identity.login_id)
                or not re.fullmatch(r"WTS:(?:0|[1-9]\d{0,9})", identity.desktop_session_id)):
            raise DesktopOperationError("WINDOW_IDENTITY_REJECTED", "UIA requires complete process birth and HWND evidence", safe_retry=True)
        return {"hwnd": hwnd, "process_id": identity.process_id,
                "process_birth": identity.process_birth, "login_id": identity.login_id,
                "desktop_session_id": identity.desktop_session_id}

    @classmethod
    def _exact_selector(cls, selector: Any) -> Mapping[str, Any]:
        """Re-check the profile route rules immediately before any native call."""
        if (not isinstance(selector, Mapping) or not isinstance(selector.get("selector_id"), str)
                or not selector["selector_id"]):
            raise DesktopOperationError("DESKTOP_PROFILE_INVALID", "UIA operations require an exact selector object carrying its selector_id", safe_retry=True)
        validate_uia_properties(selector["selector_id"], selector.get("properties"),
                                error_code="DESKTOP_PROFILE_INVALID")
        return selector

    @classmethod
    def _exact_selector_set(cls, selectors: Any, required_names: tuple[str, ...]) -> Mapping[str, Any]:
        if not isinstance(selectors, Mapping):
            raise DesktopOperationError("DESKTOP_PROFILE_INVALID", "UIA multi-selector operations require a mapping of exact selectors", safe_retry=True)
        for name in required_names:
            cls._exact_selector(selectors.get(name))
        return selectors

    def read(self, identity: WindowIdentity, selector: Mapping[str, Any]) -> str:
        base = self._base(identity)
        selector = self._exact_selector(selector)
        result = self._runner({**base, "action": "read", "selector": dict(selector)})
        if result.get("selector_id") != selector.get("selector_id") or not isinstance(result.get("value"), str):
            raise DesktopOperationError("UIA_READBACK_UNKNOWN", "UIA selector readback did not match its exact selector", side_effect_started=True, safe_retry=False)
        return result["value"]

    def invoke(self, identity: WindowIdentity, selector: Mapping[str, Any], *, selection: bool = False) -> Mapping[str, Any]:
        action = "select" if selection else "invoke"
        base = self._base(identity)
        selector = self._exact_selector(selector)
        result = self._runner({**base, "action": action, "selector": dict(selector)})
        expected = "selected" if selection else "invoked"
        if result.get(expected) is not True or result.get("selector_id") != selector.get("selector_id"):
            raise DesktopOperationError("UIA_READBACK_UNKNOWN", "UIA did not confirm the exact control pattern", side_effect_started=True, safe_retry=False)
        if selection and (not isinstance(result.get("readback"), str)
                          or not result["readback"]):
            raise DesktopOperationError("UIA_READBACK_UNKNOWN", "UIA selection did not read back the exact selected control", side_effect_started=True, safe_retry=False)
        return result

    def set_value(self, identity: WindowIdentity, selector: Mapping[str, Any], value: str) -> None:
        if not isinstance(value, str) or len(value.encode("utf-8")) > _MAX_SOURCE_BYTES:
            raise DesktopOperationError("UIA_VALUE_LIMIT", "UIA text value exceeds the fixed bound", safe_retry=True)
        base = self._base(identity)
        selector = self._exact_selector(selector)
        expected = __import__("hashlib").sha256(value.encode("utf-8")).hexdigest()
        result = self._runner({**base, "action": "set_value", "selector": dict(selector), "value": value})
        if result.get("set") is not True or result.get("selector_id") != selector.get("selector_id") or result.get("value_sha256") != expected:
            raise DesktopOperationError("UIA_READBACK_UNKNOWN", "UIA value setter did not return exact content-hash readback", side_effect_started=True, safe_retry=False)

    def execute_shell(self, identity: WindowIdentity, selectors: Mapping[str, Any], source: bytes,
                      source_sha256: str, *, timeout_s: int = 60) -> Mapping[str, Any]:
        if not isinstance(source, bytes) or len(source) > _MAX_SOURCE_BYTES:
            raise DesktopOperationError("SOURCE_ARTIFACT_UNVERIFIED", "registered Java source exceeds the UIA shell size bound", safe_retry=True)
        import hashlib
        actual = hashlib.sha256(source).hexdigest()
        if actual != source_sha256:
            raise DesktopOperationError("SOURCE_ARTIFACT_UNVERIFIED", "registered Java source changed before the UIA gateway", safe_retry=True)
        try:
            text = source.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise DesktopOperationError("SOURCE_ARTIFACT_UNVERIFIED", "Java source is not valid UTF-8", safe_retry=True) from exc
        if type(timeout_s) is not int or not 1 <= timeout_s <= 60:
            raise DesktopOperationError("INVALID_REQUEST", "UIA shell timeout must be between 1 and 60 seconds", safe_retry=True)
        base = self._base(identity)
        self._exact_selector_set(selectors, ("shell_input", "shell_run", "shell_output", "shell_busy"))
        result = self._runner({**base, "action": "shell_execute", "selectors": dict(selectors),
                               "source": text, "source_sha256": actual, "timeout_seconds": timeout_s}, timeout_s=timeout_s + 5)
        if (result.get("executed") is not True or result.get("source_sha256") != actual
                or not isinstance(result.get("output"), str) or len(result["output"]) > 200000
                or (result.get("busy_observed") is not True and result.get("output_changed") is not True)):
            raise DesktopOperationError("UIA_SHELL_READBACK_UNKNOWN", "Java Shell execution lacks exact source and completion/output readback", side_effect_started=True, safe_retry=False)
        return {**result, "source_sha256": actual, "output_sha256": __import__("hashlib").sha256(result["output"].encode("utf-8")).hexdigest(),
                "gateway": "WINDOWS_UIAUTOMATION_COMSOL_JAVA_SHELL"}

    def save_copy(self, identity: WindowIdentity, selectors: Mapping[str, Any], destination: str) -> None:
        base = self._base(identity)
        self._exact_selector_set(selectors, ("save_copy", "save_path", "save_confirm"))
        result = self._runner({**base, "action": "save_copy", "selectors": dict(selectors), "destination": destination}, timeout_s=20)
        if result.get("save_dialog_confirmed") is not True or result.get("destination") != destination:
            raise DesktopOperationError("SAVE_COPY_UNVERIFIED", "UIA save dialog did not confirm the exact target path", side_effect_started=True, safe_retry=False)
