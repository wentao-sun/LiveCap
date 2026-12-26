using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32.SafeHandles;

class Launcher {
    static readonly string Root = AppDomain.CurrentDomain.BaseDirectory;

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern SafeFileHandle CreateFile(string path, uint access, uint share, IntPtr security, uint disposition, uint flags, IntPtr template);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern uint GetFinalPathNameByHandle(SafeFileHandle handle, StringBuilder path, uint length, uint flags);

    static string ResolvedDirectory(string path) {
        const uint ShareReadWriteDelete = 7, OpenExisting = 3, BackupSemantics = 0x02000000;
        using (var handle = CreateFile(path, 0, ShareReadWriteDelete, IntPtr.Zero, OpenExisting, BackupSemantics, IntPtr.Zero)) {
            if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
            var resolved = new StringBuilder(32768);
            uint length = GetFinalPathNameByHandle(handle, resolved, (uint)resolved.Capacity, 0);
            if (length == 0 || length >= resolved.Capacity)
                throw new IOException("无法读取目录连接目标：" + path);
            return resolved.ToString().TrimEnd(Path.DirectorySeparatorChar);
        }
    }

    // 创建配置目录 Junction，带超时控制与事后目标绝对路径校验。
    static void CreateJunction(string local, string shared) {
        var link = new ProcessStartInfo {
            FileName = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), "cmd.exe"),
            Arguments = "/d /u /v:off /c mklink /J \"%DLR_LINK_PATH%\" \"%DLR_SHARED_PATH%\"",
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.Unicode, StandardErrorEncoding = Encoding.Unicode
        };
        link.EnvironmentVariables["DLR_LINK_PATH"] = local;
        link.EnvironmentVariables["DLR_SHARED_PATH"] = shared;
        using (var process = Process.Start(link)) {
            var output = process.StandardOutput.ReadToEndAsync();
            var error = process.StandardError.ReadToEndAsync();
            if (!process.WaitForExit(10000)) {
                try { process.Kill(); } catch (InvalidOperationException) { }
                throw new IOException("创建配置目录连接超时。");
            }
            process.WaitForExit();
            if (process.ExitCode != 0)
                throw new IOException("无法连接共享配置：" + error.Result + output.Result);
            // 事后校验：链接必须存在，且解析后的目标绝对路径与共享配置一致。
            if (!Directory.Exists(local))
                throw new IOException("配置目录连接创建后不存在：" + local);
            string resolved;
            try {
                resolved = ResolvedDirectory(local);
            } catch (Exception failure) {
                throw new IOException("无法核对配置目录连接目标：" + local, failure);
            }
            if (!String.Equals(resolved, ResolvedDirectory(shared), StringComparison.OrdinalIgnoreCase))
                throw new IOException("配置目录连接目标与共享配置不一致：" + local + " -> " + resolved);
        }
    }

    static bool TryGetAttributes(string path, out FileAttributes attributes) {
        try {
            attributes = File.GetAttributes(path);
            return true;
        } catch (FileNotFoundException) { attributes = 0; return false; }
        catch (DirectoryNotFoundException) { attributes = 0; return false; }
        catch (IOException) { attributes = 0; return false; }
    }

    static bool IsReparsePoint(string path) {
        FileAttributes attributes;
        return TryGetAttributes(path, out attributes) && (attributes & FileAttributes.ReparsePoint) != 0;
    }

    // 判断链接解析后的目标是否与 shared 一致；悬空或无法解析时返回 false。
    static bool JunctionTargetMatches(string link, string shared) {
        try {
            return String.Equals(ResolvedDirectory(link), ResolvedDirectory(shared), StringComparison.OrdinalIgnoreCase);
        } catch (Exception) {
            return false;
        }
    }

    // 仅摘除重解析点壳本身（非递归），绝不穿透删除链接目标目录内容。
    static void UnlinkReparsePoint(string link) {
        try {
            Directory.Delete(link, false);
            return;
        } catch (IOException) {
            // 回退到 cmd rmdir（不带 /s），同样只移除链接本身。
        } catch (UnauthorizedAccessException) {
            // 回退到 cmd rmdir（不带 /s），同样只移除链接本身。
        }
        var rmdir = new ProcessStartInfo {
            FileName = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), "cmd.exe"),
            Arguments = "/d /u /v:off /c rmdir \"%DLR_LINK_PATH%\"",
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.Unicode, StandardErrorEncoding = Encoding.Unicode
        };
        rmdir.EnvironmentVariables["DLR_LINK_PATH"] = link;
        using (var process = Process.Start(rmdir)) {
            if (!process.WaitForExit(10000)) {
                try { process.Kill(); } catch (InvalidOperationException) { }
                throw new IOException("移除旧的配置目录连接超时：" + link);
            }
            process.WaitForExit();
            if (process.ExitCode != 0)
                throw new IOException("无法移除旧的配置目录连接：" + link);
        }
    }

    static readonly string[] SharedFiles = { "config.ini", "URL_config.ini" };

    static readonly UTF8Encoding ConfigEncoding = new UTF8Encoding(false, true);
    static readonly Regex SavePath = new Regex(@"^[ \t]*直播保存路径\(不填则默认\)[ \t]*=");

    static string RecentSnapshotDirectory() {
        return Path.Combine(Root, "历史版本备份", "共享配置最近");
    }

    // 记录公共配置的恢复动作，便于事后核对；该目录不纳入提交。
    static bool RecordRestore(string message) {
        try {
            string directory = Path.Combine(Root, "历史版本备份");
            Directory.CreateDirectory(directory);
            File.AppendAllText(Path.Combine(directory, "配置恢复记录.txt"),
                DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + "  " + message + Environment.NewLine,
                ConfigEncoding);
            return true;
        } catch (IOException) {
            return false;
        } catch (UnauthorizedAccessException) {
            return false;
        }
    }

    static void CheckLocalDirectory(string directory) {
        string absolute = Path.GetFullPath(directory).TrimEnd(Path.DirectorySeparatorChar);
        string root = Path.GetFullPath(Root).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
        if (!absolute.StartsWith(root, StringComparison.OrdinalIgnoreCase)
                || !String.Equals(ResolvedDirectory(directory), ResolvedDirectory(Root) + "\\" + absolute.Substring(root.Length),
                                  StringComparison.OrdinalIgnoreCase))
            throw new IOException("配置目录指向意外位置：" + directory);
    }

    static string ReadConfig(string path) {
        try {
            if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("配置文件包含重解析点");
            CheckLocalDirectory(Path.GetDirectoryName(path));
            return ConfigEncoding.GetString(File.ReadAllBytes(path)).TrimStart('\uFEFF');
        } catch (FileNotFoundException) {
            return null;
        } catch (DirectoryNotFoundException) {
            return null;
        } catch (DecoderFallbackException) {
            return "\0";
        } catch (UnauthorizedAccessException error) {
            throw new IOException("配置访问被拒绝：" + path, error);
        } catch (IOException error) {
            throw new IOException("无法读取配置：" + path + "。" + error.Message, error);
        }
    }

    static int FindSavePathLine(string[] lines) {
        string section = null;
        var sections = new HashSet<string>(StringComparer.Ordinal);
        var keys = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        int index = -1;
        for (int i = 0; i < lines.Length; i++) {
            string line = lines[i].Trim();
            if (line.Length == 0 || line.StartsWith("#") || line.StartsWith(";")) continue;
            if (line.StartsWith("[") && line.EndsWith("]") && line.Length > 2) {
                section = line.Substring(1, line.Length - 2);
                if (String.IsNullOrWhiteSpace(section) || !sections.Add(section)) return -1;
                keys.Clear();
                continue;
            }
            int separator = line.IndexOf('=');
            if (section == null || separator <= 0 || !keys.Add(line.Substring(0, separator).TrimEnd())) return -1;
            if (section == "录制设置" && SavePath.IsMatch(line)) {
                if (index != -1) return -1;
                index = i;
            }
        }
        return index;
    }

    static string ConfigProblem(string name, string text) {
        if (text == null) return "缺失";
        if (name == "config.ini" && String.IsNullOrWhiteSpace(text)) return "为空";
        if (text.IndexOf('\0') >= 0 || (name == "config.ini" && FindSavePathLine(text.Split('\n')) < 0))
            return "格式损坏或缺少有效的保存路径设置";
        return null;
    }

    // 优先选择最近副本，跳过损坏的备份，再检查版本内及历史快照。
    static IEnumerable<string> ConfigSources(string name, string versionDirectory) {
        yield return Path.Combine(RecentSnapshotDirectory(), name);
        string backups = Path.Combine(versionDirectory, "backups");
        if (Directory.Exists(backups)) {
            CheckLocalDirectory(backups);
            foreach (string path in Directory.GetFiles(backups, name + "_*").OrderByDescending(File.GetLastWriteTimeUtc))
                yield return path;
        }
        string snapshots = Path.Combine(Root, "历史版本备份", "配置快照");
        if (Directory.Exists(snapshots)) {
            CheckLocalDirectory(snapshots);
            foreach (string directory in Directory.GetDirectories(snapshots).OrderByDescending(Directory.GetLastWriteTimeUtc))
                yield return Path.Combine(directory, name);
        }
    }

    static void WriteConfig(string path, string text, bool replace, string backup = null) {
        string temporary = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try {
            byte[] bytes = ConfigEncoding.GetBytes(text);
            using (var stream = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                stream.Write(bytes, 0, bytes.Length);
                stream.Flush(true);
            }
            if (replace) File.Replace(temporary, path, backup);
            else File.Move(temporary, path);
        } finally {
            if (File.Exists(temporary)) File.Delete(temporary);
        }
    }

    static string PrepareSharedConfig(string versionDirectory) {
        string shared = Path.Combine(Root, "共享配置");
        string legacyCore = Path.Combine(versionDirectory, "DouyinLiveRecorder_v4.0.7");
        string local = Directory.Exists(legacyCore)
            ? Path.Combine(legacyCore, "config")
            : Path.Combine(versionDirectory, "config");
        Directory.CreateDirectory(shared);
        CheckLocalDirectory(shared);
        Directory.CreateDirectory(Path.Combine(Root, "download"));
        string backup = null;
        bool localExists = Directory.Exists(local);
        bool localIsLink = IsReparsePoint(local);
        if (localIsLink) {
            // 已是 Junction：悬空或目标不匹配时仅摘除链接壳后重建，绝不递归删除目标。
            if (!JunctionTargetMatches(local, shared)) {
                UnlinkReparsePoint(local);
            }
        } else if (localExists) {
            // 普通目录：先把缺失的共享配置补齐，再整目录快照备份。
            foreach (string name in SharedFiles) {
                string source = Path.Combine(local, name);
                string target = Path.Combine(shared, name);
                if (!File.Exists(target)) {
                    string original = ReadConfig(source);
                    if (ConfigProblem(name, original) == null) WriteConfig(target, original, false);
                }
            }
            backup = Path.Combine(Root, "历史版本备份", "配置快照", Path.GetFileName(versionDirectory) + "_" + DateTime.Now.ToString("yyyyMMdd_HHmmss") + "_" + Guid.NewGuid().ToString("N").Substring(0,8));
            Directory.CreateDirectory(Path.GetDirectoryName(backup));
            CheckLocalDirectory(Path.GetDirectoryName(backup));
            Directory.Move(local, backup);
        }
        if (!Directory.Exists(local)) {
            try {
                CreateJunction(local, shared);
            } catch {
                if (backup != null && !Directory.Exists(local)) Directory.Move(backup, local);
                throw;
            }
        }
        if (!IsReparsePoint(local) || !JunctionTargetMatches(local, shared))
            throw new IOException("录制器配置目录未指向公共配置：" + local);

        var notices = new List<string>();
        foreach (string name in SharedFiles) {
            string path = Path.Combine(shared, name);
            string original = ReadConfig(path);
            string problem = ConfigProblem(name, original);
            string text = original;
            string found = null;
            if (problem != null) {
                foreach (string source in ConfigSources(name, versionDirectory)) {
                    try { text = ReadConfig(source); }
                    catch (IOException) { continue; }
                    if (ConfigProblem(name, text) != null) continue;
                    found = source;
                    break;
                }
                if (found == null) {
                    if (name != "config.ini" && original == null) continue;
                    throw new IOException(name + problem + "，未找到可用备份。请恢复有效的共享配置后重试。");
                }
            }
            if (name == "config.ini") {
                string[] lines = text.Split('\n');
                int index = FindSavePathLine(lines);
                string currentVal = lines[index].Substring(lines[index].IndexOf('=') + 1).Trim();
                bool hasCustomPublic = lines.Any(l => l.TrimStart().StartsWith("管理端公共保存目录") && l.Contains("=") && l.Substring(l.IndexOf('=') + 1).Trim().Length > 0);
                if (String.IsNullOrEmpty(currentVal) && !hasCustomPublic) {
                    string ending = lines[index].EndsWith("\r") ? "\r" : "";
                    lines[index] = "直播保存路径(不填则默认) = " + Path.Combine(Root, "download") + ending;
                    text = String.Join("\n", lines);
                }
            }
            if (text != original) {
                string preserved = problem != null && original != null
                    ? path + ".invalid." + Guid.NewGuid().ToString("N") : null;
                WriteConfig(path, text, original != null, preserved);
                if (found != null) {
                    string message = name + problem + "，已从备份恢复。";
                    if (preserved != null) message += " 原文件保留为 " + Path.GetFileName(preserved) + "。";
                    bool logged = RecordRestore(message + " 来源：" + found);
                    notices.Add(logged ? message : message + " 恢复记录写入失败。");
                }
            }
            try {
                string directory = RecentSnapshotDirectory();
                Directory.CreateDirectory(directory);
                CheckLocalDirectory(directory);
                string snapshot = Path.Combine(directory, name);
                string previous = ReadConfig(snapshot);
                if (previous != text) WriteConfig(snapshot, text, previous != null);
            } catch (IOException) {
                notices.Add(name + "的最近副本未更新，请检查备份目录。");
            } catch (UnauthorizedAccessException) {
                notices.Add(name + "的最近副本未更新，请检查备份目录权限。");
            }
        }
        return String.Join(Environment.NewLine, notices);
    }

    // 重复打开窗口时不能改写正在使用的核心保存路径。
    static bool ManagementPortOpen() {
        int port;
        if (!Int32.TryParse(Environment.GetEnvironmentVariable("DLR_PORT"), out port) || port < 1 || port > 65535) port = 8765;
        var address = Environment.GetEnvironmentVariable("DLR_HOST") == "::1" ? System.Net.IPAddress.IPv6Loopback : System.Net.IPAddress.Loopback;
        try {
            using (var client = new System.Net.Sockets.TcpClient(address.AddressFamily)) {
                var pending = client.BeginConnect(address, port, null, null);
                using (var wait = pending.AsyncWaitHandle) {
                    if (!wait.WaitOne(400)) return false;
                    client.EndConnect(pending);
                    return true;
                }
            }
        } catch (System.Net.Sockets.SocketException) { return false; }
    }

    [STAThread]
    static int Main() {
        try {
            var latest = Directory.GetDirectories(Root)
                .Select(path => new { Path = path, Number = ParseVersion(Path.GetFileName(path)) })
                .Where(v => v.Number != null && File.Exists(Path.Combine(v.Path, "DouyinLiveRecorderWeb.exe")))
                .OrderByDescending(v => v.Number).FirstOrDefault();
            if (latest == null) throw new FileNotFoundException("未找到版本文件夹，请保留 v2.0.0 这样的版本目录。");
            string directory = latest.Path;
            string notice;
            using (var hash = SHA256.Create())
            using (var mutex = new Mutex(false, "Local\\DLR-" + Convert.ToBase64String(hash.ComputeHash(
                       Encoding.Unicode.GetBytes(ResolvedDirectory(Root).ToUpperInvariant()))).Replace('/', '_'))) {
                try {
                    if (!mutex.WaitOne(TimeSpan.FromSeconds(15))) throw new IOException("另一个启动器正在准备配置，请稍后重试。");
                } catch (AbandonedMutexException) {
                    // 上次启动器异常退出，本次继续校验当前文件。
                }
                try {
                    notice = ManagementPortOpen() ? "" : PrepareSharedConfig(directory);
                    Process.Start(new ProcessStartInfo { FileName = Path.Combine(directory, "DouyinLiveRecorderWeb.exe"), WorkingDirectory = directory, UseShellExecute = false });
                } finally {
                    mutex.ReleaseMutex();
                }
            }
            if (notice.Length != 0) MessageBox.Show(notice, "共享配置", MessageBoxButtons.OK, MessageBoxIcon.Information);
            return 0;
        } catch (Exception error) {
            MessageBox.Show("启动失败：" + error.Message, "直播录制管理", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    static Version ParseVersion(string name) {
        Version value;
        return Regex.IsMatch(name, @"^v\d+(?:\.\d+){1,3}$") && Version.TryParse(name.Substring(1), out value) ? value : null;
    }
}
