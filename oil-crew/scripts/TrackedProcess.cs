using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace OilCrew
{
    public sealed class TrackedProcess : IDisposable
    {
        private const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;
        private const int JobObjectBasicAccountingInformation = 1;
        private const int JobObjectExtendedLimitInformation = 9;
        private const uint CREATE_SUSPENDED = 0x00000004;
        private const uint CREATE_NO_WINDOW = 0x08000000;
        private const uint WAIT_OBJECT_0 = 0x00000000;
        private const uint TH32CS_SNAPPROCESS = 0x00000002;
        private const uint PROCESS_TERMINATE = 0x0001;
        private const uint PROCESS_SET_QUOTA = 0x0100;
        private const uint PROCESS_QUERY_LIMITED_INFORMATION = 0x1000;
        private const uint SYNCHRONIZE = 0x00100000;
        private const uint PROCESS_TRACK_ACCESS = PROCESS_TERMINATE | PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE;
        private static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        private struct STARTUPINFOW
        {
            public int cb; public string lpReserved; public string lpDesktop; public string lpTitle;
            public int dwX; public int dwY; public int dwXSize; public int dwYSize;
            public int dwXCountChars; public int dwYCountChars; public int dwFillAttribute;
            public uint dwFlags; public short wShowWindow; public short cbReserved2;
            public IntPtr lpReserved2; public IntPtr hStdInput; public IntPtr hStdOutput; public IntPtr hStdError;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct PROCESS_INFORMATION { public IntPtr hProcess; public IntPtr hThread; public uint dwProcessId; public uint dwThreadId; }

        [StructLayout(LayoutKind.Sequential)]
        private struct JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        {
            public long TotalUserTime; public long TotalKernelTime;
            public long ThisPeriodTotalUserTime; public long ThisPeriodTotalKernelTime;
            public uint TotalPageFaultCount; public uint TotalProcesses;
            public uint ActiveProcesses; public uint TotalTerminatedProcesses;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct JOBOBJECT_BASIC_LIMIT_INFORMATION
        {
            public long PerProcessUserTimeLimit; public long PerJobUserTimeLimit; public uint LimitFlags;
            public UIntPtr MinimumWorkingSetSize; public UIntPtr MaximumWorkingSetSize;
            public uint ActiveProcessLimit; public UIntPtr Affinity; public uint PriorityClass; public uint SchedulingClass;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct IO_COUNTERS
        {
            public ulong ReadOperationCount; public ulong WriteOperationCount; public ulong OtherOperationCount;
            public ulong ReadTransferCount; public ulong WriteTransferCount; public ulong OtherTransferCount;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        {
            public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation; public IO_COUNTERS IoInfo;
            public UIntPtr ProcessMemoryLimit; public UIntPtr JobMemoryLimit;
            public UIntPtr PeakProcessMemoryUsed; public UIntPtr PeakJobMemoryUsed;
        }

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        private struct PROCESSENTRY32W
        {
            public uint dwSize; public uint cntUsage; public uint th32ProcessID;
            public UIntPtr th32DefaultHeapID; public uint th32ModuleID; public uint cntThreads;
            public uint th32ParentProcessID; public int pcPriClassBase; public uint dwFlags;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string szExeFile;
        }

        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        private static extern bool CreateProcessW(string lpApplicationName, StringBuilder lpCommandLine,
            IntPtr lpProcessAttributes, IntPtr lpThreadAttributes, bool bInheritHandles, uint dwCreationFlags,
            IntPtr lpEnvironment, string lpCurrentDirectory, ref STARTUPINFOW lpStartupInfo, out PROCESS_INFORMATION lpProcessInformation);

        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        private static extern IntPtr CreateJobObjectW(IntPtr lpJobAttributes, string lpName);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool SetInformationJobObject(IntPtr hJob, int infoClass, ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION info, uint len);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool QueryInformationJobObject(IntPtr hJob, int infoClass, out JOBOBJECT_BASIC_ACCOUNTING_INFORMATION info, uint len, IntPtr retLen);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool IsProcessInJob(IntPtr hProcess, IntPtr hJob, out bool result);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool TerminateJobObject(IntPtr hJob, uint exitCode);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern uint ResumeThread(IntPtr hThread);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetProcessTimes(IntPtr hProcess, out long creationTime, out long exitTime, out long kernelTime, out long userTime);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool TerminateProcess(IntPtr hProcess, uint exitCode);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint pid);

        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        private static extern bool Process32FirstW(IntPtr snap, ref PROCESSENTRY32W entry);

        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        private static extern bool Process32NextW(IntPtr snap, ref PROCESSENTRY32W entry);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool CloseHandle(IntPtr hObject);

        private IntPtr _hProcess;
        private IntPtr _hJob;
        private bool _jobActive;
        private readonly uint _pid;
        private readonly long _creationTime;
        private readonly Dictionary<uint, long> _verified = new Dictionary<uint, long>();

        public int ProcessId { get { return unchecked((int)_pid); } }

        private TrackedProcess(IntPtr hProcess, IntPtr hJob, bool jobActive, uint pid, long creationTime)
        {
            _hProcess = hProcess;
            _hJob = hJob;
            _jobActive = jobActive;
            _pid = pid;
            _creationTime = creationTime;
            if (creationTime > 0) _verified[pid] = creationTime;
        }

        public static TrackedProcess Start(string exePath, string[] args, string workDir, bool noWindow)
        {
            IntPtr hJob = IntPtr.Zero;
            PROCESS_INFORMATION pi = new PROCESS_INFORMATION();
            try
            {
                STARTUPINFOW si = new STARTUPINFOW();
                si.cb = Marshal.SizeOf(typeof(STARTUPINFOW));

                hJob = CreateJobObjectW(IntPtr.Zero, null);
                if (hJob != IntPtr.Zero)
                {
                    JOBOBJECT_EXTENDED_LIMIT_INFORMATION jinfo = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
                    jinfo.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                    if (!SetInformationJobObject(hJob, JobObjectExtendedLimitInformation, ref jinfo, (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION))))
                    {
                        CloseHandle(hJob);
                        hJob = IntPtr.Zero;
                    }
                }

                StringBuilder cmd = new StringBuilder(BuildCmdLine(exePath, args));
                uint flags = CREATE_SUSPENDED | (noWindow ? CREATE_NO_WINDOW : 0u);
                string cwd = string.IsNullOrEmpty(workDir) ? null : workDir;
                if (!CreateProcessW(exePath, cmd, IntPtr.Zero, IntPtr.Zero, true, flags, IntPtr.Zero, cwd, ref si, out pi))
                    throw new Win32Exception(Marshal.GetLastWin32Error(), "CreateProcessW failed");

                long ct = 0, xt, kt, ut;
                if (!GetProcessTimes(pi.hProcess, out ct, out xt, out kt, out ut)) ct = 0;

                bool jobActive = false;
                if (hJob != IntPtr.Zero)
                    jobActive = AssignProcessToJobObject(hJob, pi.hProcess);

                if (ResumeThread(pi.hThread) == unchecked((uint)-1))
                {
                    int err = Marshal.GetLastWin32Error();
                    TerminateProcess(pi.hProcess, 1);
                    throw new Win32Exception(err, "ResumeThread failed");
                }
                CloseHandle(pi.hThread);
                pi.hThread = IntPtr.Zero;

                TrackedProcess tp = new TrackedProcess(pi.hProcess, hJob, jobActive, pi.dwProcessId, ct);
                pi.hProcess = IntPtr.Zero;
                hJob = IntPtr.Zero;
                return tp;
            }
            finally
            {
                if (pi.hThread != IntPtr.Zero) CloseHandle(pi.hThread);
                if (pi.hProcess != IntPtr.Zero) { TerminateProcess(pi.hProcess, 1); CloseHandle(pi.hProcess); }
                if (hJob != IntPtr.Zero) CloseHandle(hJob);
            }
        }

        public bool Wait(int timeoutMs)
        {
            if (_hProcess == IntPtr.Zero) return true;
            SweepAndAdoptDescendants();
            if (timeoutMs <= 0)
                return WaitForSingleObject(_hProcess, 0) == WAIT_OBJECT_0;

            Stopwatch sw = Stopwatch.StartNew();
            while (true)
            {
                long elapsed = sw.ElapsedMilliseconds;
                if (elapsed >= timeoutMs)
                {
                    SweepAndAdoptDescendants();
                    return WaitForSingleObject(_hProcess, 0) == WAIT_OBJECT_0;
                }
                int remaining = (int)(timeoutMs - elapsed);
                int slice = elapsed < 500 ? 20 : 100;
                if (slice > remaining) slice = remaining;
                if (WaitForSingleObject(_hProcess, (uint)slice) == WAIT_OBJECT_0)
                    return true;
                SweepAndAdoptDescendants();
            }
        }

        public int GetExitCode()
        {
            if (_hProcess == IntPtr.Zero) return 1;
            uint code;
            if (!GetExitCodeProcess(_hProcess, out code)) return 1;
            return unchecked((int)code);
        }

        public void KillTree(uint exitCode)
        {
            SweepAndAdoptDescendants();
            if (_jobActive && _hJob != IntPtr.Zero)
            {
                TerminateJobObject(_hJob, exitCode);
                Stopwatch sw = Stopwatch.StartNew();
                while (true)
                {
                    JOBOBJECT_BASIC_ACCOUNTING_INFORMATION acct;
                    if (!QueryInformationJobObject(_hJob, JobObjectBasicAccountingInformation, out acct, (uint)Marshal.SizeOf(typeof(JOBOBJECT_BASIC_ACCOUNTING_INFORMATION)), IntPtr.Zero))
                        break;
                    if (acct.ActiveProcesses == 0 || sw.ElapsedMilliseconds >= 3000) break;
                    Thread.Sleep(20);
                }
            }
            KillVerifiedTreeFallback(exitCode);
        }

        private void SweepAndAdoptDescendants()
        {
            if (_creationTime <= 0) return;
            uint selfPid = unchecked((uint)Process.GetCurrentProcess().Id);
            List<KeyValuePair<uint, uint>> edges = SnapshotProcesses();

            List<uint> existing = new List<uint>(_verified.Keys);
            List<uint> exited = new List<uint>();
            foreach (uint pid in existing)
            {
                if (pid == _pid) continue;
                IntPtr chk = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, false, pid);
                if (chk == IntPtr.Zero) { _verified.Remove(pid); continue; }
                try
                {
                    long ct, xt, kt, ut;
                    if (!GetProcessTimes(chk, out ct, out xt, out kt, out ut) || ct != _verified[pid])
                        _verified.Remove(pid);
                    else if (WaitForSingleObject(chk, 0) == WAIT_OBJECT_0)
                        exited.Add(pid);
                }
                finally { CloseHandle(chk); }
            }

            bool changed = true;
            while (changed)
            {
                changed = false;
                foreach (KeyValuePair<uint, uint> edge in edges)
                {
                    uint pid = edge.Key;
                    uint ppid = edge.Value;
                    if (pid == 0 || pid == 4 || pid == selfPid || _verified.ContainsKey(pid)) continue;
                    long parentCt;
                    if (!_verified.TryGetValue(ppid, out parentCt)) continue;
                    IntPtr h = OpenProcess(PROCESS_TRACK_ACCESS, false, pid);
                    if (h == IntPtr.Zero) continue;
                    try
                    {
                        long ct, xt, kt, ut;
                        if (GetProcessTimes(h, out ct, out xt, out kt, out ut) && ct >= parentCt)
                        {
                            _verified[pid] = ct;
                            changed = true;
                            if (WaitForSingleObject(h, 0) == WAIT_OBJECT_0)
                            {
                                exited.Add(pid);
                            }
                            else if (_jobActive && _hJob != IntPtr.Zero)
                            {
                                bool inJob;
                                if (!IsProcessInJob(h, _hJob, out inJob) || !inJob)
                                    AssignProcessToJobObject(_hJob, h);
                            }
                        }
                    }
                    finally { CloseHandle(h); }
                }
            }
            foreach (uint pid in exited) _verified.Remove(pid);
        }

        private void KillVerifiedTreeFallback(uint exitCode)
        {
            uint selfPid = unchecked((uint)Process.GetCurrentProcess().Id);
            for (int pass = 0; pass < 20; pass++)
            {
                bool discoveredNew = false;
                bool anyLive = false;
                List<KeyValuePair<uint, uint>> edges = SnapshotProcesses();
                Dictionary<uint, IntPtr> killHandles = new Dictionary<uint, IntPtr>();
                try
                {
                    if (_creationTime > 0)
                    {
                        List<uint> existing = new List<uint>(_verified.Keys);
                        foreach (uint pid in existing)
                        {
                            if (pid == _pid) continue;
                            IntPtr chk = OpenProcess(PROCESS_TRACK_ACCESS, false, pid);
                            if (chk == IntPtr.Zero) { _verified.Remove(pid); continue; }
                            long ct, xt, kt, ut;
                            if (!GetProcessTimes(chk, out ct, out xt, out kt, out ut) || ct != _verified[pid])
                            {
                                CloseHandle(chk);
                                _verified.Remove(pid);
                            }
                            else
                            {
                                if (WaitForSingleObject(chk, 0) != WAIT_OBJECT_0) anyLive = true;
                                killHandles[pid] = chk;
                            }
                        }

                        bool changed = true;
                        while (changed)
                        {
                            changed = false;
                            foreach (KeyValuePair<uint, uint> edge in edges)
                            {
                                uint pid = edge.Key;
                                uint ppid = edge.Value;
                                if (pid == 0 || pid == 4 || pid == selfPid || _verified.ContainsKey(pid)) continue;
                                long parentCt;
                                if (!_verified.TryGetValue(ppid, out parentCt)) continue;
                                IntPtr h = OpenProcess(PROCESS_TRACK_ACCESS, false, pid);
                                if (h == IntPtr.Zero) continue;
                                long ct, xt, kt, ut;
                                if (GetProcessTimes(h, out ct, out xt, out kt, out ut) && ct >= parentCt)
                                {
                                    _verified[pid] = ct;
                                    killHandles[pid] = h;
                                    discoveredNew = true;
                                    changed = true;
                                    if (WaitForSingleObject(h, 0) != WAIT_OBJECT_0) anyLive = true;
                                }
                                else
                                {
                                    CloseHandle(h);
                                }
                            }
                        }

                        foreach (KeyValuePair<uint, IntPtr> kv in killHandles)
                        {
                            if (WaitForSingleObject(kv.Value, 0) != WAIT_OBJECT_0)
                            {
                                TerminateProcess(kv.Value, exitCode);
                                WaitForSingleObject(kv.Value, 200);
                            }
                        }
                    }

                    if (_hProcess != IntPtr.Zero && WaitForSingleObject(_hProcess, 0) != WAIT_OBJECT_0)
                    {
                        anyLive = true;
                        TerminateProcess(_hProcess, exitCode);
                        WaitForSingleObject(_hProcess, 200);
                    }
                }
                finally
                {
                    foreach (IntPtr h in killHandles.Values) CloseHandle(h);
                }
                if (!discoveredNew && !anyLive) break;
                Thread.Sleep(25);
            }
        }

        private static List<KeyValuePair<uint, uint>> SnapshotProcesses()
        {
            List<KeyValuePair<uint, uint>> list = new List<KeyValuePair<uint, uint>>();
            IntPtr snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
            if (snap == INVALID_HANDLE_VALUE || snap == IntPtr.Zero) return list;
            try
            {
                PROCESSENTRY32W pe = new PROCESSENTRY32W();
                pe.dwSize = (uint)Marshal.SizeOf(typeof(PROCESSENTRY32W));
                if (Process32FirstW(snap, ref pe))
                {
                    do { list.Add(new KeyValuePair<uint, uint>(pe.th32ProcessID, pe.th32ParentProcessID)); }
                    while (Process32NextW(snap, ref pe));
                }
            }
            finally { CloseHandle(snap); }
            return list;
        }

        public void Dispose()
        {
            if (_hJob != IntPtr.Zero) { CloseHandle(_hJob); _hJob = IntPtr.Zero; _jobActive = false; }
            if (_hProcess != IntPtr.Zero) { CloseHandle(_hProcess); _hProcess = IntPtr.Zero; }
        }

        private static string BuildCmdLine(string exePath, string[] args)
        {
            StringBuilder sb = new StringBuilder();
            AppendQuoted(sb, exePath);
            if (args != null)
            {
                foreach (string a in args) { sb.Append(' '); AppendQuoted(sb, a ?? ""); }
            }
            return sb.ToString();
        }

        private static void AppendQuoted(StringBuilder sb, string arg)
        {
            if (arg.Length != 0 && !NeedsQuotes(arg)) { sb.Append(arg); return; }
            sb.Append('"');
            int idx = 0;
            while (idx < arg.Length)
            {
                char c = arg[idx++];
                if (c == '\\')
                {
                    int bs = 1;
                    while (idx < arg.Length && arg[idx] == '\\') { bs++; idx++; }
                    if (idx == arg.Length) sb.Append('\\', bs * 2);
                    else if (arg[idx] == '"') { sb.Append('\\', bs * 2 + 1); sb.Append('"'); idx++; }
                    else sb.Append('\\', bs);
                }
                else if (c == '"') sb.Append('\\').Append('"');
                else sb.Append(c);
            }
            sb.Append('"');
        }

        private static bool NeedsQuotes(string s)
        {
            foreach (char c in s) if (char.IsWhiteSpace(c) || c == '"') return true;
            return false;
        }
    }
}
