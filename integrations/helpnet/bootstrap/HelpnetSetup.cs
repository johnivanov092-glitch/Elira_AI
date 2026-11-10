// Common transport only. All installed actions remain in the approved personal Apply script.
using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Net;
using System.Net.Security;
using System.Reflection;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.7.2")]

namespace Helpnet.Bootstrap {
internal sealed class Failure : Exception {
    internal readonly string Code;
    internal Failure(string code) : base(code) { Code = code; }
}
internal static class Data {
    internal static readonly UTF8Encoding Utf8 = new UTF8Encoding(false, true);
    internal static Dictionary<string, object> Object(object value) {
        var result = value as Dictionary<string, object>;
        if (result == null) throw new Failure("package_invalid");
        return result;
    }
    internal static Dictionary<string, object> Parse(byte[] bytes) {
        if (bytes.Length > 131072) throw new Failure("package_invalid");
        var text = Utf8.GetString(bytes).TrimStart('\uFEFF');
        return Object(new JavaScriptSerializer { MaxJsonLength = 131072, RecursionLimit = 16 }.DeserializeObject(text));
    }
    internal static byte[] Encode(object value) { return Utf8.GetBytes(new JavaScriptSerializer().Serialize(value)); }
    internal static string Text(Dictionary<string, object> value, string key) {
        object item;
        if (!value.TryGetValue(key, out item) || !(item is string)) throw new Failure("package_invalid");
        return (string)item;
    }
    internal static long Number(Dictionary<string, object> value, string key) {
        object item;
        if (!value.TryGetValue(key, out item) || !(item is int || item is long || item is decimal || item is double)) throw new Failure("package_invalid");
        var number = Convert.ToDouble(item, CultureInfo.InvariantCulture);
        if (Double.IsNaN(number) || Double.IsInfinity(number) || number != Math.Truncate(number) || Math.Abs(number) > 9007199254740991d) throw new Failure("package_invalid");
        return checked((long)number);
    }
    internal static double Epoch(Dictionary<string, object> value, string key) {
        object item;
        if (!value.TryGetValue(key, out item) || !(item is int || item is long || item is decimal || item is double)) throw new Failure("package_invalid");
        var number = Convert.ToDouble(item, CultureInfo.InvariantCulture);
        if (Double.IsNaN(number) || Double.IsInfinity(number) || number <= 0 || number > 253402300799d) throw new Failure("package_invalid");
        return number;
    }
    internal static string[] Strings(Dictionary<string, object> value, string key) {
        object item;
        if (!value.TryGetValue(key, out item) || !(item is object[])) throw new Failure("package_invalid");
        var list = (object[])item;
        if (list.Any(x => !(x is string))) throw new Failure("package_invalid");
        return list.Cast<string>().ToArray();
    }
    internal static void Keys(Dictionary<string, object> value, params string[] keys) {
        if (value.Count != keys.Length || keys.Any(x => !value.ContainsKey(x))) throw new Failure("package_invalid");
    }
    internal static string Hash(byte[] bytes) {
        using (var hash = SHA256.Create()) return BitConverter.ToString(hash.ComputeHash(bytes)).Replace("-", "").ToLowerInvariant();
    }
    internal static bool Matches(string value, string pattern) { return value != null && Regex.IsMatch(value, "\\A(?:" + pattern + ")\\z", RegexOptions.CultureInvariant); }
    internal static void Require(bool condition, string code) { if (!condition) throw new Failure(code); }
    internal static long Now { get { return (long)(DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds; } }
    internal static string Code(string text) {
        if (text == null || text.Length > 30 || text.Any(character => character > 127)) throw new Failure("code_invalid");
        text = text.ToUpperInvariant();
        const string unit = "[0-9A-HJKMNP-TV-Z]";
        if (Matches(text, "[0-7]" + unit + "{4}-" + unit + "{5}-" + unit + "{5}-" + unit + "{5}-" + unit + "{6}")) text = text.Replace("-", "");
        if (!Matches(text, "[0-7]" + unit + "{25}")) throw new Failure("code_invalid");
        return text;
    }
    internal static string Secret() {
        var bytes = new byte[32];
        using (var random = RandomNumberGenerator.Create()) random.GetBytes(bytes);
        return Convert.ToBase64String(bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_');
    }
    internal static byte[] Read(Stream stream, int maximum, int deadlineSeconds = 0) {
        using (var memory = new MemoryStream()) {
            var watch = Stopwatch.StartNew();
            var buffer = new byte[65536]; int count;
            while ((count = stream.Read(buffer, 0, buffer.Length)) > 0) {
                if (deadlineSeconds > 0 && watch.Elapsed.TotalSeconds > deadlineSeconds) throw new Failure("transport_failed");
                if (memory.Length + count > maximum) throw new Failure("package_invalid");
                memory.Write(buffer, 0, count);
            }
            return memory.ToArray();
        }
    }
}
internal static class Guard {
    private static readonly string[] Owners = { "S-1-5-18", "S-1-5-32-544" };
    private static readonly FileSystemRights Writes = FileSystemRights.Write | FileSystemRights.Delete | FileSystemRights.DeleteSubdirectoriesAndFiles | FileSystemRights.ChangePermissions | FileSystemRights.TakeOwnership;
    internal static void Path(string path, bool secret) {
        var full = System.IO.Path.GetFullPath(path);
        Data.Require(System.IO.Path.IsPathRooted(full) && !full.StartsWith("\\\\", StringComparison.Ordinal), "foreign_owner");
        for (var item = full; item != null; item = System.IO.Path.GetDirectoryName(item)) {
            if (File.Exists(item) || Directory.Exists(item)) Data.Require((File.GetAttributes(item) & FileAttributes.ReparsePoint) == 0, "foreign_owner");
        }
        if (!secret || !(File.Exists(full) || Directory.Exists(full))) return;
        FileSystemSecurity acl = Directory.Exists(full) ? (FileSystemSecurity)Directory.GetAccessControl(full) : File.GetAccessControl(full);
        Data.Require(Owners.Contains(acl.GetOwner(typeof(SecurityIdentifier)).Value), "foreign_owner");
        foreach (FileSystemAccessRule rule in acl.GetAccessRules(true, true, typeof(SecurityIdentifier))) {
            if (rule.AccessControlType != AccessControlType.Allow || (rule.PropagationFlags & PropagationFlags.InheritOnly) != 0) continue;
            Data.Require(Owners.Contains(rule.IdentityReference.Value) || (rule.FileSystemRights & (Writes | FileSystemRights.ReadData | FileSystemRights.ReadExtendedAttributes)) == 0, "foreign_owner");
        }
    }
    internal static void DirectoryPrivate(string path) {
        Path(path, true);
        if (Directory.Exists(path)) return;
        var acl = new DirectorySecurity();
        acl.SetOwner(new SecurityIdentifier("S-1-5-32-544")); acl.SetAccessRuleProtection(true, false);
        foreach (var sid in Owners) acl.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(sid), FileSystemRights.FullControl, InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit, PropagationFlags.None, AccessControlType.Allow));
        Directory.CreateDirectory(path, acl); Path(path, true);
    }
    internal static byte[] Read(string path, int maximum) {
        Path(path, true);
        using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read)) return Data.Read(stream, maximum);
    }
    internal static byte[] ReadOwned(string path, int maximum) {
        // Public installed scripts/status may retain read-only Users access.
        // A report reads hashes only; arbitrary write access still refuses it.
        Path(path, false); var acl = File.GetAccessControl(path);
        Data.Require(Owners.Contains(acl.GetOwner(typeof(SecurityIdentifier)).Value), "foreign_owner");
        foreach (FileSystemAccessRule rule in acl.GetAccessRules(true, true, typeof(SecurityIdentifier))) {
            if (rule.AccessControlType == AccessControlType.Allow && (rule.PropagationFlags & PropagationFlags.InheritOnly) == 0)
                Data.Require(Owners.Contains(rule.IdentityReference.Value) || (rule.FileSystemRights & Writes) == 0, "foreign_owner");
        }
        using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read)) return Data.Read(stream, maximum);
    }
    internal static void Write(string path, byte[] bytes) {
        Path(path, true); DirectoryPrivate(System.IO.Path.GetDirectoryName(path));
        var temporary = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try {
            using (var stream = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None)) { stream.Write(bytes, 0, bytes.Length); stream.Flush(true); }
            Path(temporary, true);
            if (File.Exists(path)) File.Replace(temporary, path, null); else File.Move(temporary, path);
            Data.Require(Data.Hash(Read(path, Math.Max(bytes.Length, 1))) == Data.Hash(bytes), "state_write_failed");
        } finally { if (File.Exists(temporary)) File.Delete(temporary); }
    }
}
internal sealed class Identity {
    internal string Device, Installation, Grant;
    internal static Identity Read(TransportConfig trusted) {
        var root = System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "Helpnet", "EliraRegistration");
        Guard.Path(root, true);
        var config = Data.Parse(Guard.Read(System.IO.Path.Combine(root, "elira-registration.json"), 32768));
        Data.Require(Data.Text(config, "url") == trusted.Origin + "/register" && Data.Text(config, "registrar_cert_sha256").ToUpperInvariant() == trusted.Pin, "identity_changed");
        var identity = new Identity { Device = Data.Text(config, "device"), Grant = Data.Text(config, "grant") };
        var plaintext = ProtectedData.Unprotect(Guard.Read(System.IO.Path.Combine(root, "installation.id"), 32768), null, DataProtectionScope.LocalMachine);
        try { identity.Installation = Data.Utf8.GetString(plaintext); } finally { Array.Clear(plaintext, 0, plaintext.Length); }
        Data.Require(Data.Matches(identity.Device, "client-[a-f0-9]{24}") && Data.Matches(identity.Installation, "[a-f0-9]{32}") && Data.Matches(identity.Grant, "[A-Za-z0-9_-]{43}"), "identity_changed");
        return identity;
    }
}
internal sealed class TransportConfig {
    internal string Origin, Pin;
    internal static TransportConfig Load() {
        using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("Helpnet.Transport")) {
            Data.Require(stream != null, "transport_invalid");
            var data = Data.Parse(Data.Read(stream, 4096));
            Data.Keys(data, "protocol", "origin", "registrar_cert_sha256");
            var result = new TransportConfig { Origin = Data.Text(data, "origin"), Pin = Data.Text(data, "registrar_cert_sha256").ToUpperInvariant() };
            Data.Require(Data.Number(data, "protocol") == 1 && result.Origin == "https://10.203.77.2:8743" && Data.Matches(result.Pin, "[A-F0-9]{64}"), "transport_invalid");
            return result;
        }
    }
}
internal interface IWire {
    Dictionary<string, object> Json(string action, Dictionary<string, object> body);
    byte[] Package(Dictionary<string, object> body, int expectedSize);
}
internal sealed class PrivateTls : IWire {
    private readonly TransportConfig config;
    internal PrivateTls(TransportConfig value) { config = value; }
    internal static bool Certificate(string pin, X509Certificate certificate, X509Chain chain, SslPolicyErrors errors) {
        if (certificate == null || chain == null || (errors & ~SslPolicyErrors.RemoteCertificateChainErrors) != 0) return false;
        foreach (var status in chain.ChainStatus) if ((status.Status & ~X509ChainStatusFlags.UntrustedRoot) != 0) return false;
        using (var leaf = new X509Certificate2(certificate)) return leaf.NotBefore.ToUniversalTime() <= DateTime.UtcNow && DateTime.UtcNow <= leaf.NotAfter.ToUniversalTime() && Data.Hash(leaf.RawData).ToUpperInvariant() == pin;
    }
    private byte[] Post(string action, Dictionary<string, object> body, int maximum, bool binary) {
        Data.Require(new[] { "redeem", "package", "status" }.Contains(action), "transport_invalid");
        var request = (HttpWebRequest)WebRequest.Create(config.Origin + "/maintenance/bootstrap-" + action);
        request.Proxy = null; request.AllowAutoRedirect = false; request.KeepAlive = false;
        request.Timeout = 15000; request.ReadWriteTimeout = 15000; request.Method = "POST"; request.ContentType = "application/json";
        request.ConnectionGroupName = "HelpnetBootstrap-" + config.Pin;
        request.ServerCertificateValidationCallback = (sender, certificate, chain, errors) => Certificate(config.Pin, certificate, chain, errors);
        var bytes = Data.Encode(body); Data.Require(bytes.Length <= 32768, "package_invalid"); request.ContentLength = bytes.Length;
        try {
            using (var output = request.GetRequestStream()) output.Write(bytes, 0, bytes.Length);
            using (var response = (HttpWebResponse)request.GetResponse()) {
                Data.Require(response.StatusCode == HttpStatusCode.OK, "permission_denied");
                Data.Require(response.ContentLength >= 0 && response.ContentLength <= maximum, "package_invalid");
                Data.Require(response.ContentType.StartsWith(binary ? "application/zip" : "application/json", StringComparison.OrdinalIgnoreCase), "package_invalid");
                using (var stream = response.GetResponseStream()) {
                    var data = Data.Read(stream, maximum, binary ? 120 : 30);
                    Data.Require(data.LongLength == response.ContentLength, "package_invalid"); return data;
                }
            }
        } catch (WebException error) {
            var response = error.Response as HttpWebResponse;
            if (response != null) { var code = (int)response.StatusCode; response.Dispose(); throw new Failure(code >= 400 && code < 500 ? "permission_denied" : "transport_failed"); }
            throw new Failure(error.Status == WebExceptionStatus.TrustFailure || error.Status == WebExceptionStatus.SecureChannelFailure ? "tls_failed" : "transport_failed");
        } finally { request.Abort(); }
    }
    public Dictionary<string, object> Json(string action, Dictionary<string, object> body) { return Data.Parse(Post(action, body, 131072, false)); }
    public byte[] Package(Dictionary<string, object> body, int expectedSize) {
        Data.Require(expectedSize > 0 && expectedSize <= PackageFiles.Maximum, "package_invalid");
        var result = Post("package", body, expectedSize, true); Data.Require(result.Length == expectedSize, "package_invalid"); return result;
    }
}
internal static class PackageFiles {
    internal const int Maximum = 67108864;
    internal static readonly string[] Allowed = {
        "manifest.json", "context.json", "module/maintenance-bootstrap.json", "Apply-HelpnetMaintenance.ps1", "Apply-HelpnetMaintenance.cmd",
        "metadata/Get-HelpnetPlatform.ps1", "metadata/Register-HelpnetElira.ps1", "metadata/Update-HelpnetMetadata.ps1", "metadata/metadata-update.json",
        "module/HelpnetMaintenance.Core.ps1", "module/HelpnetMaintenance.Components.ps1", "module/HelpnetMaintenance.Native.ps1", "module/Invoke-HelpnetMaintenance.ps1", "module/Bootstrap-HelpnetMaintenance.ps1", "module/Remove-HelpnetMaintenance.ps1", "module/Invoke-HelpnetSshServicing.ps1",
        "payload/registration/Get-HelpnetPlatform.ps1", "payload/registration/Register-HelpnetElira.ps1", "payload/ssh/Get-HelpnetPlatform.ps1", "payload/ssh/Set-HelpnetEliraSsh.ps1", "payload/endpoint/Get-HelpnetPlatform.ps1", "payload/endpoint/Set-HelpnetEndpointRefresh.ps1", "payload/endpoint/Refresh-HelpnetEndpoint.ps1",
        "payload/branding/Get-HelpnetPlatform.ps1", "payload/branding/Show-Helpnet.ps1", "payload/branding/brand-mark.png", "payload/branding/Helpnet.ico", "payload/branding/ui-manifest.json", "payload/branding/Update-HelpnetBranding.ps1",
        "vendor/wireguard.msi", "vendor/rustdesk.exe", "recovery/elira-registration.json", "recovery/module-credential.json", "recovery/device.conf", "recovery/password.txt"
    };
    internal static void Descriptor(Dictionary<string, object> value, Identity identity) {
        Data.Keys(value, "issue_id", "job_id", "device", "installation", "package_request_id", "kind", "operations", "package_sha256", "manifest_sha256", "request_sha256", "source_manifest_sha256", "size", "expires_at", "code_expires_at");
        Data.Require(Data.Text(value, "device") == identity.Device && Data.Text(value, "installation") == identity.Installation, "identity_changed");
        Data.Require(Data.Matches(Data.Text(value, "issue_id"), "bootstrap-[a-f0-9]{32}") && Data.Matches(Data.Text(value, "job_id"), "maintenance-[a-f0-9]{32}") && Data.Matches(Data.Text(value, "package_request_id"), "[a-f0-9]{32}"), "package_invalid");
        foreach (var name in new[] { "package_sha256", "manifest_sha256", "request_sha256", "source_manifest_sha256" }) Data.Require(Data.Matches(Data.Text(value, name), "[a-f0-9]{64}"), "package_invalid");
        Data.Require(Data.Number(value, "size") > 0 && Data.Number(value, "size") <= Maximum && Data.Epoch(value, "expires_at") > Data.Now && Data.Epoch(value, "expires_at") <= Data.Now + 3660 && Data.Epoch(value, "code_expires_at") <= Data.Epoch(value, "expires_at"), "package_invalid");
        var kind = Data.Text(value, "kind"); var operations = Data.Strings(value, "operations");
        Data.Require((kind == "initial_patch" && operations.SequenceEqual(new[] { "registration.refresh", "module.update" })) || (kind == "recovery" && operations.SequenceEqual(new[] { "module.update" })), "package_invalid");
    }
    internal static void Extract(byte[] archive, Dictionary<string, object> descriptor, Identity identity, string target) {
        Descriptor(descriptor, identity);
        Data.Require(archive.Length == Data.Number(descriptor, "size") && archive.Length <= Maximum && Data.Hash(archive) == Data.Text(descriptor, "package_sha256"), "package_invalid");
        var files = new Dictionary<string, byte[]>(StringComparer.Ordinal);
        using (var memory = new MemoryStream(archive, false)) using (var zip = new ZipArchive(memory, ZipArchiveMode.Read, false)) {
            Data.Require(zip.Entries.Count > 1 && zip.Entries.Count <= Allowed.Length, "package_invalid");
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase); long total = 0;
            foreach (var entry in zip.Entries) {
                Data.Require(Allowed.Contains(entry.FullName, StringComparer.Ordinal) && seen.Add(entry.FullName) && (((entry.ExternalAttributes >> 16) & 61440) != 40960) && (entry.ExternalAttributes & 1024) == 0, "package_invalid");
                total += entry.Length; Data.Require(entry.Length <= Maximum && total <= 134217728, "package_invalid");
                using (var stream = entry.Open()) {
                    var bytes = Data.Read(stream, entry.FullName == "manifest.json" ? 65536 : Maximum);
                    Data.Require(bytes.LongLength == entry.Length, "package_invalid"); files.Add(entry.FullName, bytes);
                }
            }
        }
        Data.Require(files.ContainsKey("manifest.json") && files.ContainsKey("Apply-HelpnetMaintenance.ps1") && Data.Hash(files["manifest.json"]) == Data.Text(descriptor, "manifest_sha256"), "package_invalid");
        var manifest = Data.Parse(files["manifest.json"]);
        Data.Require(Data.Number(manifest, "protocol") == 1 && Data.Text(manifest, "device") == identity.Device && Data.Text(manifest, "installation") == identity.Installation, "identity_changed");
        foreach (var field in new[] { "kind", "request_sha256", "source_manifest_sha256" }) Data.Require(Data.Text(manifest, field) == Data.Text(descriptor, field), "package_invalid");
        Data.Require(Data.Text(manifest, "request_id") == Data.Text(descriptor, "package_request_id") && Data.Strings(manifest, "operations").SequenceEqual(Data.Strings(descriptor, "operations")), "package_invalid");
        var created = Data.Number(manifest, "created"); var expires = Data.Number(manifest, "expires");
        Data.Require(created <= Data.Now + 60 && expires > Data.Now && expires > created && expires - created <= 3600 && Data.Epoch(descriptor, "expires_at") <= expires, "package_invalid");
        var expected = Data.Object(manifest["files"]);
        Data.Require(expected.Count == files.Count - 1, "package_invalid");
        foreach (var file in files) if (file.Key != "manifest.json") Data.Require(Data.Text(expected, file.Key) == Data.Hash(file.Value), "package_invalid");
        Guard.DirectoryPrivate(target);
        foreach (var file in files) {
            var path = System.IO.Path.Combine(target, file.Key.Replace('/', System.IO.Path.DirectorySeparatorChar));
            if (File.Exists(path)) Data.Require(Data.Hash(Guard.Read(path, Maximum)) == Data.Hash(file.Value), "package_invalid");
            else Guard.Write(path, file.Value);
        }
    }
}
internal sealed class NativeDiagnostic {
    internal const string Prefix = "HELPNET_NATIVE_DIAGNOSTIC:";
    private static readonly string[] Stages = { "startup", "platform", "package_validation", "legacy_migration", "backup_acl", "initial_prepare", "metadata_update", "registration", "module_bootstrap", "local_receipt", "recovery", "complete" };
    private static readonly string[] Codes = { "cancelled", "foreign_owner", "interrupted", "package_invalid", "permission_denied", "postcondition_failed", "precondition_changed", "recovery_required", "component_missing", "native_failed", "reboot_required", "unsupported_platform", "unknown", "ok" };
    internal string Stage, Code;
    internal bool MutationStarted;
    internal Dictionary<string, object> Public() { return new Dictionary<string, object> { { "protocol", 1 }, { "stage", Stage }, { "code", Code }, { "mutation_started", MutationStarted } }; }
    internal bool MatchesExit(int exitCode) { return (Code == "ok") == (exitCode == 0); }
    internal static NativeDiagnostic Read(object value) {
        try {
            var data = Data.Object(value); Data.Keys(data, "protocol", "stage", "code", "mutation_started");
            Data.Require((data["protocol"] is int || data["protocol"] is long) && Data.Number(data, "protocol") == 1 && data["mutation_started"] is bool, "package_invalid");
            var stage = Data.Text(data, "stage"); var code = Data.Text(data, "code");
            Data.Require(Stages.Contains(stage) && Codes.Contains(code) && (stage == "complete") == (code == "ok"), "package_invalid");
            return new NativeDiagnostic { Stage = stage, Code = code, MutationStarted = (bool)data["mutation_started"] };
        } catch (Failure) { return null; }
    }
    internal static NativeDiagnostic Parse(string text) {
        // The four fixed fields need no escaping. Reject escaped/duplicate keys
        // before JavaScriptSerializer can normalize or overwrite them.
        if (text.Length > 2048 || text.IndexOf('\\') >= 0 || Regex.Matches(text, "\"[^\"]*\"\\s*:").Count != 4) return null;
        try { return Read(Data.Parse(Data.Utf8.GetBytes(text))); }
        catch (ArgumentException) { return null; }
        catch (InvalidOperationException) { return null; }
        catch (FormatException) { return null; }
        catch (OverflowException) { return null; }
        catch (Failure) { return null; }
    }
    internal static NativeDiagnostic FromAttempt(Dictionary<string, object> attempt) {
        object value;
        var diagnostic = attempt.TryGetValue("native_diagnostic", out value) ? Read(value) : null;
        if (diagnostic == null || !attempt.TryGetValue("capture_complete", out value) || !(value is bool) || !(bool)value || !attempt.ContainsKey("native_exit_code")) return null;
        return diagnostic.MatchesExit(checked((int)Data.Number(attempt, "native_exit_code"))) ? diagnostic : null;
    }
    internal static string Append(string message, NativeDiagnostic diagnostic, int? exitCode) {
        if (!exitCode.HasValue || exitCode.Value == 0) return message;
        return message + Environment.NewLine + (diagnostic == null ? "Подробная причина локального отказа недоступна." : "Этап: " + diagnostic.Stage + ". Причина: " + diagnostic.Code + ".");
    }
}
internal sealed class NativeCapture {
    private readonly StringBuilder line = new StringBuilder();
    private long count;
    private bool overflow, invalid;
    internal int Markers;
    internal NativeDiagnostic Diagnostic;
    internal bool Complete { get { return count <= 1048576; } }
    internal void Feed(char[] buffer, int length) {
        count += length;
        for (var i = 0; i < length; i++) {
            if (buffer[i] == '\n') { EndLine(); continue; }
            if (overflow) continue;
            if (line.Length == 4096) { overflow = true; invalid = true; line.Clear(); continue; }
            line.Append(buffer[i]);
        }
    }
    private void EndLine() {
        if (!overflow) {
            var text = line.ToString().TrimEnd('\r');
            if (text.StartsWith(NativeDiagnostic.Prefix, StringComparison.Ordinal)) {
                Markers++; var parsed = NativeDiagnostic.Parse(text.Substring(NativeDiagnostic.Prefix.Length));
                if (parsed == null || Markers != 1) invalid = true;
                else Diagnostic = parsed;
            }
        }
        overflow = false; line.Clear();
    }
    internal void Finish() { if (line.Length != 0 || overflow) EndLine(); }
    internal static NativeDiagnostic Merge(NativeCapture stdout, NativeCapture stderr, int exitCode) {
        if (!stdout.Complete || !stderr.Complete || stdout.invalid || stderr.invalid || stdout.Markers + stderr.Markers != 1) return null;
        var diagnostic = stdout.Diagnostic ?? stderr.Diagnostic;
        return diagnostic != null && diagnostic.MatchesExit(exitCode) ? diagnostic : null;
    }
}
internal sealed class NativeResult { internal int ExitCode; internal bool CaptureComplete; internal NativeDiagnostic Diagnostic; }
internal interface INative { NativeResult Execute(string script, Action<int, long> started); }
internal sealed class PowerShellNative : INative {
    private static string Quote(string path) { Data.Require(path.IndexOf('"') < 0, "package_invalid"); return "\"" + path + "\""; }
    private static Task<NativeCapture> Drain(StreamReader reader) {
        return Task.Factory.StartNew(() => { var capture = new NativeCapture(); var buffer = new char[4096]; int length; while ((length = reader.Read(buffer, 0, buffer.Length)) > 0) capture.Feed(buffer, length); capture.Finish(); return capture; }, TaskCreationOptions.LongRunning);
    }
    public NativeResult Execute(string script, Action<int, long> started) {
        Guard.Path(script, true);
        var executable = System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
        var start = new ProcessStartInfo(executable, "-NoLogo -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File " + Quote(script) + " -Quiet") {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            WorkingDirectory = System.IO.Path.GetDirectoryName(script)
        };
        // Do not inherit PS7's incompatible module search path into Windows PowerShell 5.1.
        foreach (var key in start.EnvironmentVariables.Keys.Cast<string>().Where(key => String.Equals(key, "PSMODULEPATH", StringComparison.OrdinalIgnoreCase)).ToArray()) start.EnvironmentVariables.Remove(key);
        start.EnvironmentVariables["PSMODULEPATH"] = System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "System32", "WindowsPowerShell", "v1.0", "Modules");
        using (var process = new Process { StartInfo = start }) {
            Data.Require(process.Start(), "native_start_failed");
            started(process.Id, (long)(process.StartTime.ToUniversalTime() - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds);
            process.StandardInput.Close();
            var stdout = Drain(process.StandardOutput); var stderr = Drain(process.StandardError);
            // A timeout never authorizes a second native invocation or kills an in-flight installer.
            if (!process.WaitForExit(600000)) throw new Failure("native_unconfirmed");
            process.WaitForExit();
            Data.Require(Task.WaitAll(new Task[] { stdout, stderr }, 15000), "native_unconfirmed");
            return new NativeResult { ExitCode = process.ExitCode, CaptureComplete = stdout.Result.Complete && stderr.Result.Complete, Diagnostic = NativeCapture.Merge(stdout.Result, stderr.Result, process.ExitCode) };
        }
    }
}
internal sealed class Outcome {
    internal string State, Message; internal int? NativeExitCode;
    internal NativeDiagnostic Diagnostic;
    internal object ServerJob;
    internal object Public() { return new { protocol = 1, state = State, message = Message, native_exit_code = NativeExitCode, native_diagnostic = Diagnostic == null ? null : Diagnostic.Public(), server_job = ServerJob }; }
}
internal sealed class ReportTrace {
    internal string Stage = "target";
    internal string Device;
    internal string RequestId;
    internal readonly Dictionary<string, object> Checks = new Dictionary<string, object>();
    internal void At(string stage) { Stage = stage; }
    internal static string Code(Exception error) {
        var failure = error as Failure;
        if (failure != null && new[] { "foreign_owner", "package_invalid", "recovery_required", "native_unconfirmed", "identity_changed", "permission_denied" }.Contains(failure.Code)) return failure.Code;
        if (error is UnauthorizedAccessException || error is System.Security.SecurityException) return "access_denied";
        if (error is FileNotFoundException) return "file_missing";
        if (error is DirectoryNotFoundException) return "directory_missing";
        if (error is CryptographicException) return "credential_unavailable";
        if (error is TargetInvocationException || error is System.Runtime.InteropServices.COMException) return "task_query_failed";
        if (error is System.ComponentModel.Win32Exception) return "process_query_failed";
        if (error is IOException) return "io_failed";
        if (error is ArgumentException || error is InvalidOperationException || error is FormatException || error is OverflowException || error is KeyNotFoundException) return "invalid_data";
        return "check_failed";
    }
    internal Dictionary<string, object> Public(Exception error) {
        return new Dictionary<string, object> { { "protocol", 1 }, { "kind", "helpnet-recovery-diagnostic" }, { "hostname", Environment.MachineName },
            { "device", Device }, { "observed_at", Data.Now }, { "stage", Stage }, { "code", error == null ? "checks_passed" : Code(error) },
            { "checks", Checks }, { "installer_executed", false }, { "network_requests", 0 }, { "operator_attestation", false } };
    }
}
internal static class FailureReport {
    internal static string[] PreservedPaths(string registration, string root) {
        return new[] { System.IO.Path.Combine(registration, "elira-registration.json"), System.IO.Path.Combine(registration, "installation.id"),
            System.IO.Path.Combine(registration, "owns-ssh.json"), System.IO.Path.Combine(registration, "host_ed25519"), System.IO.Path.Combine(registration, "host_ed25519.pub"),
            System.IO.Path.Combine(root, "Helpnet", "client.json"), System.IO.Path.Combine(root, "ssh", "sshd_config"),
            System.IO.Path.Combine(root, "Helpnet", "VPN", "Helpnet-Client.conf"), System.IO.Path.Combine(root, "Helpnet", "State", "original-rustdesk.json") };
    }
    internal static void AssertPreservedAcl(FileSecurity acl, string elevatedSid) {
        // Exactly the canonical metadata updater's Assert-Protected policy.
        // This applies only to hash comparisons of the nine retained files.
        var trusted = new[] { "S-1-5-18", "S-1-5-32-544", "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464", elevatedSid };
        var writes = FileSystemRights.Write | FileSystemRights.Delete | FileSystemRights.DeleteSubdirectoriesAndFiles | FileSystemRights.ChangePermissions | FileSystemRights.TakeOwnership;
        Data.Require(trusted.Contains(acl.GetOwner(typeof(SecurityIdentifier)).Value), "foreign_owner");
        foreach (FileSystemAccessRule rule in acl.GetAccessRules(true, true, typeof(SecurityIdentifier))) {
            if (rule.AccessControlType == AccessControlType.Allow && (rule.PropagationFlags & PropagationFlags.InheritOnly) == 0 && (rule.FileSystemRights & writes) != 0)
                Data.Require(trusted.Contains(rule.IdentityReference.Value), "foreign_owner");
        }
    }
    internal static void HashPreservedFile(string path, string expectedHash, string registration, string root) {
        Data.Require(PreservedPaths(registration, root).Contains(path, StringComparer.OrdinalIgnoreCase) && Data.Matches(expectedHash, "[a-f0-9]{64}"), "package_invalid");
        Guard.Path(path, false);
        using (var current = WindowsIdentity.GetCurrent()) {
            Data.Require(new WindowsPrincipal(current).IsInRole(WindowsBuiltInRole.Administrator), "permission_denied");
            AssertPreservedAcl(File.GetAccessControl(path), current.User.Value);
        }
        using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read)) {
            Data.Require(stream.Length <= 1048576, "package_invalid");
            using (var sha = SHA256.Create()) Data.Require(BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant() == expectedHash, "recovery_required");
        }
    }
    private static object Com(object value, string name, BindingFlags flags, params object[] arguments) {
        return value.GetType().InvokeMember(name, flags, null, value, arguments, CultureInfo.InvariantCulture);
    }
    internal static void AbsentTask() {
        object service = null, folder = null, tasks = null;
        try {
            service = Activator.CreateInstance(Type.GetTypeFromProgID("Schedule.Service", true));
            Com(service, "Connect", BindingFlags.InvokeMethod, new object[] { Type.Missing, Type.Missing, Type.Missing, Type.Missing });
            folder = Com(service, "GetFolder", BindingFlags.InvokeMethod, "\\");
            tasks = Com(folder, "GetTasks", BindingFlags.InvokeMethod, 1);
            var count = Convert.ToInt32(Com(tasks, "Count", BindingFlags.GetProperty), CultureInfo.InvariantCulture);
            Data.Require(count >= 0 && count <= 10000, "recovery_required");
            for (var index = 1; index <= count; index++) {
                var task = Com(tasks, "Item", BindingFlags.GetProperty, index);
                try { Data.Require(!String.Equals((string)Com(task, "Name", BindingFlags.GetProperty), "Helpnet-Maintenance", StringComparison.OrdinalIgnoreCase), "recovery_required"); }
                finally { System.Runtime.InteropServices.Marshal.ReleaseComObject(task); }
            }
        } finally {
            foreach (var value in new[] { tasks, folder, service }) if (value != null && System.Runtime.InteropServices.Marshal.IsComObject(value)) System.Runtime.InteropServices.Marshal.ReleaseComObject(value);
        }
    }
    internal static Dictionary<string, object> Collect(Identity identity, string folder, string registration, string dataRoot, bool inspectTask = true, ReportTrace trace = null) {
        trace = trace ?? new ReportTrace(); trace.Device = identity.Device; trace.At("attempt_read");
        var attemptPath = System.IO.Path.Combine(folder, "attempt.json");
        var attemptBytes = Guard.Read(attemptPath, 32768); var attempt = Data.Parse(attemptBytes);
        trace.At("attempt_identity");
        Data.Require(Data.Text(attempt, "device") == identity.Device && Data.Text(attempt, "installation") == identity.Installation &&
            attempt.ContainsKey("native_started") && attempt["native_started"] is bool && (bool)attempt["native_started"] &&
            attempt.ContainsKey("capture_complete") && attempt["capture_complete"] is bool && (bool)attempt["capture_complete"] && Data.Number(attempt, "native_exit_code") != 0, "recovery_required");
        trace.Checks["finished_failed_native"] = true; trace.At("native_diagnostic");
        var diagnostic = NativeDiagnostic.FromAttempt(attempt);
        trace.Checks["failed_native_exit_code"] = Data.Number(attempt, "native_exit_code");
        trace.Checks["failed_native_diagnostic"] = diagnostic == null ? null : diagnostic.Public();
        Data.Require(diagnostic != null && diagnostic.Stage == "metadata_update", "recovery_required");
        trace.Checks["metadata_native_marker"] = true; trace.At("native_process");
        var pid = checked((int)Data.Number(attempt, "native_pid"));
        try { using (var process = Process.GetProcessById(pid)) {
            var started = (long)(process.StartTime.ToUniversalTime() - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds;
            Data.Require(started != Data.Number(attempt, "native_process_started_at") || process.HasExited, "native_unconfirmed");
        } } catch (ArgumentException) { }
        trace.Checks["original_native_exited"] = true; trace.At("descriptor");
        var descriptor = Data.Object(attempt["descriptor"]); var request = Data.Text(descriptor, "package_request_id");
        Data.Require(Data.Matches(request, "[a-f0-9]{32}") && Data.Text(descriptor, "kind") == "initial_patch" && Data.Text(descriptor, "job_id") == Data.Text(attempt, "job_id"), "recovery_required");
        trace.RequestId = request;
        trace.Checks["initial_descriptor"] = true; trace.At("manifest_read");
        var package = System.IO.Path.Combine(folder, "package"); var manifestBytes = Guard.Read(System.IO.Path.Combine(package, "manifest.json"), 131072);
        var manifest = Data.Parse(manifestBytes); var files = Data.Object(manifest["files"]);
        trace.At("manifest_binding");
        Data.Require(Data.Hash(manifestBytes) == Data.Text(descriptor, "manifest_sha256") && Data.Text(manifest, "request_id") == request &&
            Data.Text(manifest, "request_sha256") == Data.Text(descriptor, "request_sha256") && Data.Text(manifest, "device") == identity.Device, "package_invalid");
        trace.Checks["manifest_binding"] = true; trace.At("package_files"); var checkedFiles = 0;
        foreach (var file in files) {
            Data.Require(Data.Matches(file.Key, "[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*") && !file.Key.Split('/').Contains(".."), "package_invalid");
            Data.Require(Data.Hash(Guard.Read(System.IO.Path.Combine(package, file.Key.Replace('/', System.IO.Path.DirectorySeparatorChar)), PackageFiles.Maximum)) == Data.Text(files, file.Key), "package_invalid");
            trace.Checks["package_files_verified"] = ++checkedFiles;
        }
        trace.At("metadata_package");
        var metadata = Data.Parse(Guard.Read(System.IO.Path.Combine(package, "metadata", "metadata-update.json"), 16384));
        trace.At("package_context");
        Data.Require(files.ContainsKey("context.json"), "package_invalid");
        var context = Data.Parse(Guard.Read(System.IO.Path.Combine(package, "context.json"), 32768));
        Data.Require(Data.Number(context, "protocol") == 1 && Data.Text(context, "purpose") == "initial_patch" &&
            Data.Text(context, "device") == identity.Device && Data.Text(context, "expected_installation") == identity.Installation &&
            Data.Text(context, "request_id") == request, "package_invalid");
        string previousRequest = null, expectedCredential = null;
        if (context.ContainsKey("previous_initial_request_id") || context.ContainsKey("previous_initial_credential_sha256")) {
            previousRequest = Data.Text(context, "previous_initial_request_id"); expectedCredential = Data.Text(context, "previous_initial_credential_sha256");
            Data.Require(Data.Matches(previousRequest, "[a-f0-9]{32}") && previousRequest != request && Data.Matches(expectedCredential, "[a-f0-9]{64}"), "package_invalid");
        }
        trace.At("metadata_receipt");
        var receiptBytes = Guard.Read(System.IO.Path.Combine(registration, "MetadataUpdate", "receipt.json"), 32768); var receipt = Data.Parse(receiptBytes);
        trace.At("worker_read");
        var workerSha = Data.Hash(Guard.ReadOwned(System.IO.Path.Combine(registration, "Register-HelpnetElira.ps1"), 1048576));
        trace.At("platform_read"); var platformSha = Data.Hash(Guard.ReadOwned(System.IO.Path.Combine(registration, "Get-HelpnetPlatform.ps1"), 1048576));
        trace.At("metadata_binding");
        Data.Require(Data.Number(receipt, "schema") == 1 && Data.Text(receipt, "status") == "failed" && Data.Text(receipt, "phase") == "worker_replaced" &&
            Data.Text(receipt, "device") == identity.Device && Data.Text(metadata, "device") == identity.Device, "recovery_required");
        var metadataPackage = Data.Text(metadata, "package_id");
        Data.Require(Data.Matches(metadataPackage, "[a-f0-9]{64}"), "package_invalid");
        var retryPreflight = Data.Text(receipt, "package_id") != metadataPackage;
        if (retryPreflight) {
            trace.At("metadata_recovery_binding");
            Data.Require(previousRequest != null && expectedCredential != null && metadata.ContainsKey("recovery"), "recovery_required");
            var recovery = Data.Object(metadata["recovery"]);
            Data.Keys(recovery, "package_id", "receipt_sha256", "worker_sha256", "platform_sha256");
            foreach (var field in recovery.Keys) Data.Require(Data.Matches(Data.Text(recovery, field), "[a-f0-9]{64}"), "package_invalid");
            Data.Require(Data.Text(recovery, "package_id") == Data.Text(receipt, "package_id") &&
                Data.Text(recovery, "receipt_sha256") == Data.Hash(receiptBytes) &&
                Data.Text(recovery, "worker_sha256") == workerSha && workerSha == Data.Text(receipt, "worker_sha256") &&
                Data.Text(recovery, "platform_sha256") == platformSha, "recovery_required");
            metadataPackage = Data.Text(recovery, "package_id");
            trace.Checks["worker_and_platform_match_recovery"] = true;
        } else {
            Data.Require(workerSha == Data.Text(metadata, "worker_sha256") && workerSha == Data.Text(receipt, "worker_sha256") &&
                platformSha == Data.Text(metadata, "platform_sha256"), "recovery_required");
        }
        trace.Checks["metadata_worker_replaced"] = true; trace.At("metadata_before_image");
        Data.Require(Data.Hash(Guard.ReadOwned(System.IO.Path.Combine(registration, "MetadataUpdate", "Register-HelpnetElira.before.ps1"), 1048576)) == Data.Text(receipt, "old_worker_sha256"), "recovery_required");
        var expectedPaths = PreservedPaths(registration, dataRoot);
        trace.Checks["metadata_before_image"] = true; trace.At("preserved_file_set");
        var preserved = Data.Object(receipt["preserved"]);
        Data.Require(preserved.Count == expectedPaths.Length && expectedPaths.All(path => preserved.Keys.Any(key => String.Equals(key, path, StringComparison.OrdinalIgnoreCase))), "recovery_required");
        trace.At("preserved_files");
        foreach (var file in preserved) HashPreservedFile(file.Key, Data.Text(preserved, file.Key), registration, dataRoot);
        trace.Checks["preserved_files_verified"] = preserved.Count; trace.At("registration_status");
        Data.Require(Data.Utf8.GetString(Guard.ReadOwned(System.IO.Path.Combine(registration, "registration-status.txt"), 1024)).Trim('\uFEFF', '\r', '\n', ' ') == "registered", "recovery_required");
        trace.Checks["registration_status"] = "registered"; trace.At("prepared_journal");
        var preparedBytes = Guard.Read(System.IO.Path.Combine(dataRoot, "Helpnet", "State", "MaintenanceUpgrade", request, "journal.json"), 131072);
        var prepared = Data.Parse(preparedBytes);
        trace.At("prepared_binding");
        Data.Require(Data.Text(prepared, "phase") == "prepared" && Data.Text(prepared, "request_id") == request && Data.Text(prepared, "device") == identity.Device &&
            Data.Text(prepared, "manifest_sha256") == Data.Hash(manifestBytes) && Data.Text(prepared, "request_sha256") == Data.Text(descriptor, "request_sha256"), "recovery_required");
        trace.Checks["prepared_journal"] = "prepared"; trace.At("migration_journal");
        var migrationRequest = request;
        var legacyRoot = System.IO.Path.Combine(dataRoot, "Helpnet", "Backup", "legacy-renew-" + migrationRequest);
        var migrationPath = System.IO.Path.Combine(legacyRoot, "migration.json"); Guard.Path(migrationPath, true);
        if (!File.Exists(migrationPath)) {
            Data.Require(!Directory.Exists(migrationPath) && previousRequest != null && expectedCredential != null, "recovery_required");
            migrationRequest = previousRequest;
            legacyRoot = System.IO.Path.Combine(dataRoot, "Helpnet", "Backup", "legacy-renew-" + migrationRequest);
            migrationPath = System.IO.Path.Combine(legacyRoot, "migration.json");
        }
        var migrationBytes = Guard.Read(migrationPath, 32768); var migration = Data.Parse(migrationBytes);
        trace.At("migration_binding");
        Data.Require(Data.Text(migration, "phase") == "archived" && Data.Text(migration, "request_id") == migrationRequest && Data.Text(migration, "device") == identity.Device && Data.Text(migration, "installation") == identity.Installation &&
            (expectedCredential == null || Data.Text(migration, "credential_sha256") == expectedCredential), "recovery_required");
        HashPreservedFile(System.IO.Path.Combine(registration, "elira-registration.json"), Data.Text(migration, "config_sha256"), registration, dataRoot);
        trace.Checks["migration_journal"] = "archived"; trace.At("migration_credential");
        var credential = ProtectedData.Unprotect(Guard.Read(System.IO.Path.Combine(legacyRoot, "credential.dpapi"), 32768), null, DataProtectionScope.LocalMachine);
        try { Data.Require(Data.Hash(credential) == Data.Text(migration, "credential_sha256") && (expectedCredential == null || Data.Hash(credential) == expectedCredential), "recovery_required"); }
        finally { Array.Clear(credential, 0, credential.Length); }
        trace.Checks["migration_credential_verified"] = true; trace.At("module_absence");
        var module = System.IO.Path.Combine(System.IO.Path.GetDirectoryName(registration), "Maintenance"); Guard.Path(module, true);
        Data.Require(!Directory.Exists(module) && !File.Exists(module), "recovery_required"); trace.Checks["module_absent"] = true;
        trace.At("maintenance_task"); if (inspectTask) AbsentTask(); trace.Checks["maintenance_task_absent"] = inspectTask;
        var observations = new Dictionary<string, object> { { "identity_preserved", true }, { "configuration_bindings_preserved", true }, { "package_files_verified", true },
            { "no_active_child", true }, { "module_absent", true }, { retryPreflight ? "worker_and_platform_match_recovery" : "worker_and_platform_match_package", true }, { "metadata_preserved_files_match", true },
            { "maintenance_task", "absent" }, { "prepared_phase", "prepared" }, { "migration_phase", "archived" }, { "metadata_status", "failed" }, { "metadata_phase", "worker_replaced" }, { "registration_status", "registered" } };
        var reports = new Dictionary<string, object> { { "client_state_sha256", Data.Hash(Data.Encode(observations)) }, { "native_attempt_sha256", Data.Hash(attemptBytes) },
            { "prepared_journal_sha256", Data.Hash(preparedBytes) }, { "migration_journal_sha256", Data.Hash(migrationBytes) }, { "metadata_receipt_sha256", Data.Hash(receiptBytes) } };
        var result = new Dictionary<string, object> { { "protocol", retryPreflight ? 4 : 3 }, { "origin", "operator_attestation" }, { "reason", retryPreflight ? "metadata_recovery_preflight_failed" : "metadata_update_failed" }, { "phase", "prepared" },
            { "installation", identity.Installation }, { "hostname", Environment.MachineName }, { "job_id", Data.Text(attempt, "job_id") }, { "request_id", request },
            { "package_sha256", Data.Text(descriptor, "package_sha256") }, { "manifest_sha256", Data.Text(descriptor, "manifest_sha256") },
            { "request_sha256", Data.Text(descriptor, "request_sha256") }, { "source_manifest_sha256", Data.Text(descriptor, "source_manifest_sha256") },
            { "observed_at", Data.Now }, { "capture_complete", true }, { "reports", reports }, { "observations", observations },
            { "credential_sha256", Data.Text(migration, "credential_sha256") }, { "worker_sha256", workerSha }, { "platform_sha256", platformSha }, { "metadata_package_id", metadataPackage } };
        if (retryPreflight) result["previous_initial_request_id"] = previousRequest;
        foreach (var field in new[] { "native_exit_code", "native_started_at", "native_process_started_at", "native_finished_at", "native_pid" }) result[field] = Data.Number(attempt, field);
        return result;
    }
}
internal static class RecoveryDiagnostic {
    internal const string TargetDevice = "client-ffae2f42a82f46f0aa7c0e47";
    internal static bool Target(string hostname, string device) { return String.Equals(hostname, "JAN-PC", StringComparison.OrdinalIgnoreCase) && device == TargetDevice; }
    private static string SidCategory(string sid) {
        if (sid == "S-1-5-18") return "system";
        if (sid == "S-1-5-32-544") return "administrators";
        if (sid == "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464") return "trusted_installer";
        if (sid == WindowsIdentity.GetCurrent().User.Value) return "current_user";
        return "other";
    }
    internal static object[] PreservedAclSnapshot(string registration, string root) {
        var roles = new[] { "registration_config", "installation_identity", "ssh_ownership", "ssh_host_private", "ssh_host_public", "client_metadata", "ssh_config", "vpn_config", "original_rustdesk" };
        var paths = FailureReport.PreservedPaths(registration, root);
        var results = new List<object>();
        var writes = FileSystemRights.Write | FileSystemRights.Delete | FileSystemRights.DeleteSubdirectoriesAndFiles | FileSystemRights.ChangePermissions | FileSystemRights.TakeOwnership;
        for (var index = 0; index < paths.Length; index++) {
            var result = new Dictionary<string, object> { { "role", roles[index] } };
            try {
                var linked = false;
                for (var item = paths[index]; item != null; item = System.IO.Path.GetDirectoryName(item))
                    if ((File.Exists(item) || Directory.Exists(item)) && (File.GetAttributes(item) & FileAttributes.ReparsePoint) != 0) linked = true;
                var acl = File.GetAccessControl(paths[index]); var owner = acl.GetOwner(typeof(SecurityIdentifier)).Value;
                var allowed = !linked && new[] { "S-1-5-18", "S-1-5-32-544" }.Contains(owner);
                var writeRules = new List<object>();
                foreach (FileSystemAccessRule rule in acl.GetAccessRules(true, true, typeof(SecurityIdentifier))) {
                    if (rule.AccessControlType != AccessControlType.Allow || (rule.PropagationFlags & PropagationFlags.InheritOnly) != 0 || (rule.FileSystemRights & writes) == 0) continue;
                    Data.Require(writeRules.Count < 32, "recovery_required");
                    var sid = rule.IdentityReference.Value;
                    writeRules.Add(new { sid = sid, category = SidCategory(sid), mask = (long)unchecked((uint)(int)rule.FileSystemRights), inherited = rule.IsInherited });
                    allowed &= new[] { "S-1-5-18", "S-1-5-32-544" }.Contains(sid);
                }
                result["state"] = "present"; result["path_has_reparse"] = linked; result["owner_sid"] = owner; result["owner_category"] = SidCategory(owner);
                result["csharp_read_owned_acl_allowed"] = allowed; result["write_allow_rules"] = writeRules.ToArray();
            } catch (Exception error) { result["state"] = "unavailable"; result["code"] = ReportTrace.Code(error); }
            results.Add(result);
        }
        return results.ToArray();
    }
    private static object Snapshot(string path, bool status = false) {
        try {
            var attributes = File.GetAttributes(path); Data.Require((attributes & FileAttributes.Directory) == 0, "foreign_owner");
            var raw = status ? Guard.ReadOwned(path, 1024) : Guard.Read(path, 131072);
            if (status) {
                var text = Data.Utf8.GetString(raw).Trim('\uFEFF', '\r', '\n', ' ');
                return new { state = "present", status = new[] { "registered", "revoked", "retired", "not registered" }.Contains(text) ? text : "other_status" };
            }
            var value = Data.Parse(raw); var result = new Dictionary<string, object> { { "state", "present" } };
            foreach (var key in new[] { "phase", "status" }) {
                object field;
                if (value.TryGetValue(key, out field)) result[key] = field is string && new[] { "prepared", "backed_up", "worker_replaced", "verified", "archived", "authenticated", "candidate_saved", "failed", "completed", "installed_receipt_pending", "local_complete", "reported", "client_complete", "security_stopped" }.Contains((string)field) ? (string)field : "other_value";
            }
            return result;
        } catch (FileNotFoundException) { return new { state = "absent" }; }
        catch (DirectoryNotFoundException) { return new { state = "absent" }; }
        catch (Exception error) { return new { state = "unavailable", code = ReportTrace.Code(error) }; }
    }
    internal static Dictionary<string, object> Snapshots(string registration, string root, string request = null) {
        var result = new Dictionary<string, object> { { "registration_status", Snapshot(System.IO.Path.Combine(registration, "registration-status.txt"), true) },
            { "metadata_receipt", Snapshot(System.IO.Path.Combine(registration, "MetadataUpdate", "receipt.json")) }, { "preserved_file_acls", PreservedAclSnapshot(registration, root) } };
        if (Data.Matches(request, "[a-f0-9]{32}")) {
            result["prepared_journal"] = Snapshot(System.IO.Path.Combine(root, "Helpnet", "State", "MaintenanceUpgrade", request, "journal.json"));
            result["migration_journal"] = Snapshot(System.IO.Path.Combine(root, "Helpnet", "Backup", "legacy-renew-" + request, "migration.json"));
        }
        return result;
    }
    internal static Dictionary<string, object> Read() {
        var trace = new ReportTrace();
        try {
            Data.Require(String.Equals(Environment.MachineName, "JAN-PC", StringComparison.OrdinalIgnoreCase), "identity_changed");
            trace.At("identity_read"); var identity = Identity.Read(TransportConfig.Load());
            Data.Require(Target(Environment.MachineName, identity.Device), "identity_changed"); trace.Device = identity.Device; trace.Checks["target_matched"] = true;
            var root = Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData);
            var registration = System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "Helpnet", "EliraRegistration");
            return Inspect(identity, System.IO.Path.Combine(root, "Helpnet", "Bootstrap"), registration, root, true, trace);
        } catch (Exception error) { return trace.Public(error); }
    }
    internal static Dictionary<string, object> Inspect(Identity identity, string anchor, string registration, string root, bool inspectTask = true, ReportTrace trace = null) {
        trace = trace ?? new ReportTrace(); trace.Device = identity.Device;
        var snapshots = new Dictionary<string, object>(); Exception refused = null;
        try {
            snapshots["preserved_file_acls"] = PreservedAclSnapshot(registration, root);
            snapshots["registration_status"] = Snapshot(System.IO.Path.Combine(registration, "registration-status.txt"), true);
            snapshots["metadata_receipt"] = Snapshot(System.IO.Path.Combine(registration, "MetadataUpdate", "receipt.json"));
            trace.At("attempt_discovery"); Guard.Path(anchor, true);
            var folders = Directory.GetDirectories(anchor); Data.Require(folders.Length <= 100, "recovery_required"); trace.Checks["attempt_folder_count"] = folders.Length;
            var pending = folders.Where(folder => File.Exists(System.IO.Path.Combine(folder, "attempt.json")))
                .Select(folder => new { Folder = folder, Attempt = Data.Parse(Guard.Read(System.IO.Path.Combine(folder, "attempt.json"), 32768)) })
                .Where(item => item.Attempt.ContainsKey("native_finished_at") && item.Attempt.ContainsKey("native_exit_code") && Data.Number(item.Attempt, "native_exit_code") != 0)
                .OrderByDescending(item => Data.Number(item.Attempt, "native_finished_at")).FirstOrDefault();
            Data.Require(pending != null, "recovery_required");
            var diagnostic = NativeDiagnostic.FromAttempt(pending.Attempt);
            trace.Checks["selected_native_marker"] = diagnostic == null ? "unavailable" : diagnostic.Stage;
            trace.Checks["selected_native_code"] = diagnostic == null ? "unavailable" : diagnostic.Code;
            trace.Checks["selected_native_exit_code"] = Data.Number(pending.Attempt, "native_exit_code");
            trace.At("selected_descriptor"); var descriptor = Data.Object(pending.Attempt["descriptor"]); var request = Data.Text(descriptor, "package_request_id");
            Data.Require(Data.Matches(request, "[a-f0-9]{32}"), "package_invalid");
            snapshots["prepared_journal"] = Snapshot(System.IO.Path.Combine(root, "Helpnet", "State", "MaintenanceUpgrade", request, "journal.json"));
            snapshots["migration_journal"] = Snapshot(System.IO.Path.Combine(root, "Helpnet", "Backup", "legacy-renew-" + request, "migration.json"));
            FailureReport.Collect(identity, pending.Folder, registration, root, inspectTask, trace);
            trace.At("complete");
        } catch (Exception error) { refused = error; }
        var result = trace.Public(refused); result["snapshots"] = snapshots; result["quiescence_claimed"] = false;
        return result;
    }
}
internal static class DiagnosticProgram {
    [STAThread] private static int Main(string[] args) {
        if (args.Length != 0 || !new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator)) return 1;
        Application.EnableVisualStyles(); Application.SetCompatibleTextRenderingDefault(false); Application.Run(new DiagnosticForm()); return 0;
    }
}
internal sealed class DiagnosticForm : Form {
    internal DiagnosticForm() {
        Text = "Helpnet — диагностика отчёта JAN-PC"; ClientSize = new Size(640, 270); FormBorderStyle = FormBorderStyle.FixedDialog; MaximizeBox = false;
        StartPosition = FormStartPosition.CenterScreen; Font = new Font("Segoe UI", 10);
        var info = new Label { Text = "Только проверка сохранённого отказа на JAN-PC. Установка не запускается.", Location = new Point(20, 20), Size = new Size(600, 46) };
        var button = new Button { Text = "Проверить и сохранить отчёт", Location = new Point(20, 78), Size = new Size(320, 40) };
        var status = new TextBox { Location = new Point(20, 134), Size = new Size(600, 112), Multiline = true, ReadOnly = true, BorderStyle = BorderStyle.None };
        Controls.AddRange(new Control[] { info, button, status });
        button.Click += async (sender, args) => {
            button.Enabled = false;
            try {
                var result = await Task.Factory.StartNew(() => RecoveryDiagnostic.Read());
                status.Text = "Этап: " + Data.Text(result, "stage") + ". Код: " + Data.Text(result, "code") + "." + Environment.NewLine + "Сохраните JSON и передайте оператору. Это диагностика, она не подтверждает установку и не завершает задание.";
                using (var dialog = new SaveFileDialog { Filter = "Диагностика Helpnet (*.json)|*.json", FileName = "Helpnet-Diagnostic-JAN-PC.json", AddExtension = true, DefaultExt = "json" })
                    if (dialog.ShowDialog(this) == DialogResult.OK) File.WriteAllBytes(dialog.FileName, Data.Encode(result));
            } catch (Exception) { status.Text = "Не удалось сохранить диагностический файл. Действия установщика не выполнялись."; }
            finally { button.Enabled = true; }
        };
    }
}
internal sealed class ReportExport {
    internal byte[] Bytes;
    internal bool Attestation;
    internal string Stage, Code;
}
internal sealed class Runner {
    private readonly Identity identity; private readonly IWire wire; private readonly INative native; private readonly string anchor;
    internal Runner(Identity value, IWire transport, INative executor, string folder) { identity = value; wire = transport; native = executor; anchor = folder; }
    internal static Runner Installed() {
        var trusted = TransportConfig.Load();
        return new Runner(Identity.Read(trusted), new PrivateTls(trusted), new PowerShellNative(), System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData), "Helpnet", "Bootstrap"));
    }
    internal ReportExport ExportEvidence() {
        return ExportEvidenceAt(System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "Helpnet", "EliraRegistration"),
                                Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData));
    }
    internal ReportExport ExportEvidenceAt(string registration, string root, bool inspectTask = true) {
        var trace = new ReportTrace { Device = identity.Device };
        try { return new ReportExport { Bytes = ExportFailureReport(trace, registration, root, inspectTask), Attestation = true, Stage = "complete", Code = "checks_passed" }; }
        catch (Exception error) {
            var diagnostic = trace.Public(error); diagnostic["snapshots"] = RecoveryDiagnostic.Snapshots(registration, root, trace.RequestId); diagnostic["quiescence_claimed"] = false;
            return new ReportExport { Bytes = Data.Encode(diagnostic), Attestation = false, Stage = trace.Stage, Code = ReportTrace.Code(error) };
        }
    }
    private byte[] ExportFailureReport(ReportTrace trace, string registration, string root, bool inspectTask) {
        trace.At("attempt_discovery");
        Guard.Path(anchor, true); Data.Require(Directory.Exists(anchor), "recovery_required");
        var candidates = Directory.GetDirectories(anchor); Data.Require(candidates.Length <= 100, "recovery_required");
        var pending = candidates.Where(folder => File.Exists(System.IO.Path.Combine(folder, "attempt.json")))
            .Select(folder => new { Folder = folder, Attempt = Data.Parse(Guard.Read(System.IO.Path.Combine(folder, "attempt.json"), 32768)) })
            .Where(item => item.Attempt.ContainsKey("native_finished_at") && item.Attempt.ContainsKey("native_exit_code") && Data.Number(item.Attempt, "native_exit_code") != 0)
            .OrderByDescending(item => Data.Number(item.Attempt, "native_finished_at")).FirstOrDefault();
        Data.Require(pending != null, "recovery_required");
        trace.At("maintenance_mutex");
        var security = new MutexSecurity(); security.SetOwner(new SecurityIdentifier("S-1-5-32-544")); security.SetAccessRuleProtection(true, false);
        foreach (var sid in new[] { "S-1-5-18", "S-1-5-32-544" }) security.AddAccessRule(new MutexAccessRule(new SecurityIdentifier(sid), MutexRights.FullControl, AccessControlType.Allow));
        bool created;
        using (var mutex = new Mutex(false, "Global\\Helpnet-Maintenance-v1", out created, security)) {
            var actual = mutex.GetAccessControl(); var trusted = new[] { "S-1-5-18", "S-1-5-32-544" };
            Data.Require(trusted.Contains(actual.GetOwner(typeof(SecurityIdentifier)).Value), "foreign_owner");
            foreach (MutexAccessRule rule in actual.GetAccessRules(true, true, typeof(SecurityIdentifier)))
                Data.Require(rule.AccessControlType != AccessControlType.Allow || trusted.Contains(rule.IdentityReference.Value), "foreign_owner");
            bool acquired; try { acquired = mutex.WaitOne(0); } catch (AbandonedMutexException) { acquired = true; }
            Data.Require(acquired, "native_unconfirmed");
            try { return Data.Encode(FailureReport.Collect(identity, pending.Folder, registration, root, inspectTask, trace)); }
            finally { mutex.ReleaseMutex(); }
        }
    }
    private Outcome Status(Dictionary<string, object> body, Dictionary<string, object> attempt) {
        var response = wire.Json("status", body);
        Data.Require(Data.Number(response, "protocol") == 1, "package_invalid");
        var issue = Data.Object(response["issue"]); var job = Data.Object(response["job"]);
        Data.Require(Data.Text(issue, "id") == Data.Text(attempt, "issue_id") && Data.Text(job, "id") == Data.Text(attempt, "job_id") && Data.Text(job, "device") == identity.Device && Data.Text(job, "request_id") == Data.Text(Data.Object(attempt["descriptor"]), "package_request_id"), "identity_changed");
        var state = Data.Text(job, "state");
        Data.Require(new[] { "awaiting_receipt", "running", "verified", "failed", "cancelled", "expired", "unconfirmed", "queued", "planned", "cancel_requested", "finalizing" }.Contains(state), "package_invalid");
        var terminal = new[] { "verified", "failed", "cancelled", "expired", "unconfirmed" }.Contains(state);
        var nativeExit = attempt.ContainsKey("native_exit_code") ? (int?)Data.Number(attempt, "native_exit_code") : null;
        var diagnostic = NativeDiagnostic.FromAttempt(attempt);
        var message = NativeDiagnostic.Append(JobText(job), diagnostic, nativeExit);
        return new Outcome { State = terminal ? state : nativeExit.HasValue && nativeExit.Value != 0 ? "native_failed" : "awaiting_server_receipt", Message = message, NativeExitCode = nativeExit, Diagnostic = diagnostic,
            ServerJob = new { id = Data.Text(job, "id"), device = identity.Device, request_id = Data.Text(job, "request_id"), state = state, attempt = Data.Number(job, "attempt"), receipts = SafeReceipts(job) } };
    }
    private Outcome StatusOrLocal(Dictionary<string, object> body, Dictionary<string, object> attempt) {
        try { return Status(body, attempt); }
        catch (Failure error) {
            if (error.Code != "transport_failed") throw;
            var nativeExit = attempt.ContainsKey("native_exit_code") ? (int?)Data.Number(attempt, "native_exit_code") : null;
            var diagnostic = NativeDiagnostic.FromAttempt(attempt);
            var message = (nativeExit.HasValue ? "Локальный процесс завершён." : "Итог локального запуска не подтверждён.") + " Связь с сервером не подтверждена; повторный запуск обслуживания запрещён. Введите тот же код для проверки результата.";
            return new Outcome { State = nativeExit.HasValue && nativeExit.Value != 0 ? "native_failed" : "awaiting_server_receipt", NativeExitCode = nativeExit, Diagnostic = diagnostic, Message = NativeDiagnostic.Append(message, diagnostic, nativeExit) };
        }
    }
    private static object[] SafeReceipts(Dictionary<string, object> job) {
        object value;
        if (!job.TryGetValue("receipts", out value) || !(value is object[])) throw new Failure("package_invalid");
        var receipts = new List<object>();
        foreach (var item in (object[])value) {
            var receipt = Data.Object(item); var operation = Data.Text(receipt, "operation"); var status = Data.Text(receipt, "status"); var code = Data.Text(receipt, "code");
            Data.Require(new[] { "module.update", "registration.refresh" }.Contains(operation) && new[] { "verified", "failed", "skipped" }.Contains(status) && Data.Matches(code, "[a-z_]{1,48}"), "package_invalid");
            receipts.Add(new { operation = operation, status = status, code = code });
        }
        Data.Require(receipts.Count <= 2, "package_invalid"); return receipts.ToArray();
    }
    private static string JobText(Dictionary<string, object> job) {
        var text = "Результат сервера: " + Data.Text(job, "state");
        object value;
        if (job.TryGetValue("receipts", out value) && value is object[]) foreach (var item in (object[])value) {
            var receipt = Data.Object(item); var operation = Data.Text(receipt, "operation"); var status = Data.Text(receipt, "status");
            Data.Require(new[] { "module.update", "registration.refresh" }.Contains(operation) && new[] { "verified", "failed", "skipped" }.Contains(status), "package_invalid");
            var code = Data.Text(receipt, "code"); Data.Require(Data.Matches(code, "[a-z_]{1,48}"), "package_invalid");
            text += Environment.NewLine + operation + ": " + status + " (" + code + ")";
        }
        return text;
    }
    internal Outcome Run(string input, Action<string> progress) {
        var code = Data.Code(input);
        Guard.DirectoryPrivate(anchor);
        var folder = System.IO.Path.Combine(anchor, Data.Hash(Data.Utf8.GetBytes(code))); Guard.DirectoryPrivate(folder);
        var journal = System.IO.Path.Combine(folder, "attempt.json");
        Dictionary<string, object> attempt;
        if (File.Exists(journal)) {
            attempt = Data.Parse(Guard.Read(journal, 32768));
            Data.Require(Data.Number(attempt, "protocol") == 1 && Data.Text(attempt, "device") == identity.Device && Data.Text(attempt, "installation") == identity.Installation && Data.Matches(Data.Text(attempt, "nonce"), "[A-Za-z0-9_-]{43}"), "identity_changed");
        } else {
            attempt = new Dictionary<string, object> { { "protocol", 1 }, { "device", identity.Device }, { "installation", identity.Installation }, { "nonce", Data.Secret() }, { "native_started", false } };
            Guard.Write(journal, Data.Encode(attempt));
        }
        var body = new Dictionary<string, object> { { "protocol", 1 }, { "device", identity.Device }, { "installation", identity.Installation }, { "grant", identity.Grant }, { "code", code }, { "nonce", Data.Text(attempt, "nonce") } };
        Data.Require(attempt["native_started"] is bool, "package_invalid");
        if ((bool)attempt["native_started"]) { progress("Проверяю результат прежнего запуска…"); return StatusOrLocal(body, attempt); }
        progress("Проверяю одноразовый код…");
        var reply = wire.Json("redeem", body); Data.Require(Data.Number(reply, "protocol") == 1, "package_invalid");
        var descriptor = Data.Object(reply["descriptor"]); PackageFiles.Descriptor(descriptor, identity);
        var job = Data.Object(reply["job"]);
        Data.Require(Data.Text(job, "id") == Data.Text(descriptor, "job_id") && Data.Text(job, "device") == identity.Device && Data.Text(job, "request_id") == Data.Text(descriptor, "package_request_id") && Data.Text(job, "state") == "awaiting_receipt" && Data.Number(job, "attempt") == 0, "job_unavailable");
        if (attempt.ContainsKey("descriptor")) {
            var prior = Data.Object(attempt["descriptor"]);
            foreach (var key in descriptor.Keys) {
                if (key == "operations") Data.Require(Data.Strings(prior, key).SequenceEqual(Data.Strings(descriptor, key)), "identity_changed");
                else if (key == "expires_at" || key == "code_expires_at") Data.Require(Data.Epoch(prior, key) == Data.Epoch(descriptor, key), "identity_changed");
                else if (key == "size") Data.Require(Data.Number(prior, key) == Data.Number(descriptor, key), "identity_changed");
                else Data.Require(Data.Text(prior, key) == Data.Text(descriptor, key), "identity_changed");
            }
        }
        attempt["descriptor"] = descriptor; attempt["issue_id"] = Data.Text(descriptor, "issue_id"); attempt["job_id"] = Data.Text(descriptor, "job_id");
        Guard.Write(journal, Data.Encode(attempt));
        progress("Скачиваю и проверяю персональный пакет…");
        var package = wire.Package(body, checked((int)Data.Number(descriptor, "size")));
        var target = System.IO.Path.Combine(folder, "package"); PackageFiles.Extract(package, descriptor, identity, target);
        progress("Запускаю обслуживание. Дождитесь результата…");
        attempt["native_started"] = true; attempt["native_started_at"] = Data.Now; Guard.Write(journal, Data.Encode(attempt));
        var result = native.Execute(System.IO.Path.Combine(target, "Apply-HelpnetMaintenance.ps1"), (pid, started) => {
            attempt["native_pid"] = pid; attempt["native_process_started_at"] = started; Guard.Write(journal, Data.Encode(attempt));
        });
        attempt["native_exit_code"] = result.ExitCode; attempt["native_finished_at"] = Data.Now; attempt["capture_complete"] = result.CaptureComplete;
        attempt["native_diagnostic"] = result.CaptureComplete && result.Diagnostic != null && result.Diagnostic.MatchesExit(result.ExitCode) ? result.Diagnostic.Public() : null;
        Guard.Write(journal, Data.Encode(attempt));
        progress("Получаю фактический результат сервера…");
        return StatusOrLocal(body, attempt);
    }
}
internal static class Program {
    internal static bool FrameworkSupported(int release) { return release >= 461808; }
    internal static string Message(string code) {
        switch (code) {
            case "code_invalid": return "Введите код из Helpnet: 5–5–5–5–6 символов.";
            case "permission_denied": return "Код недоступен для этой установки, истёк или отозван. Обратитесь к оператору Helpnet.";
            case "tls_failed": return "Сертификат сервера не прошёл проверку. Обратитесь к оператору Helpnet.";
            case "transport_failed": return "Нет подтверждённого соединения с сервером. Проверьте VPN Helpnet и повторите проверку.";
            case "native_unconfirmed": return "Исход локального запуска ещё не подтверждён. Повторный запуск запрещён; проверьте результат тем же кодом.";
            case "framework_required": return "Требуется Microsoft .NET Framework 4.7.2 или новее. Обратитесь к оператору Helpnet.";
            case "busy": return "Установщик уже открыт. Дождитесь завершения прежнего запуска.";
            default: return "Установщик остановлен (" + code + "). Обратитесь к оператору Helpnet; повторная установка автоматически не запускается.";
        }
    }
    [STAThread] private static int Main(string[] args) {
        var stdin = args.Length == 1 && args[0] == "--stdin";
        try {
            Data.Require(args.Length == 0 || stdin, "arguments_invalid");
            Data.Require(Environment.Is64BitOperatingSystem && new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator), "administrator_required");
            using (var machine = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64)) using (var framework = machine.OpenSubKey(@"SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full"))
                Data.Require(framework != null && FrameworkSupported(Convert.ToInt32(framework.GetValue("Release", 0), CultureInfo.InvariantCulture)), "framework_required");
            ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
            var security = new MutexSecurity(); security.SetOwner(new SecurityIdentifier("S-1-5-32-544")); security.SetAccessRuleProtection(true, false);
            foreach (var sid in new[] { "S-1-5-18", "S-1-5-32-544" }) security.AddAccessRule(new MutexAccessRule(new SecurityIdentifier(sid), MutexRights.FullControl, AccessControlType.Allow));
            bool created;
            using (var mutex = new Mutex(false, "Global\\Helpnet.Bootstrap.v1", out created, security)) {
                var acl = mutex.GetAccessControl(); Data.Require(new[] { "S-1-5-18", "S-1-5-32-544" }.Contains(acl.GetOwner(typeof(SecurityIdentifier)).Value), "foreign_owner");
                foreach (MutexAccessRule rule in acl.GetAccessRules(true, true, typeof(SecurityIdentifier))) Data.Require(rule.AccessControlType != AccessControlType.Allow || new[] { "S-1-5-18", "S-1-5-32-544" }.Contains(rule.IdentityReference.Value), "foreign_owner");
                var acquired = false;
                try {
                    try { acquired = mutex.WaitOne(0); } catch (AbandonedMutexException) { acquired = true; }
                    Data.Require(acquired, "busy");
                    var runner = Runner.Installed();
                    if (stdin) {
                        string code;
                        using (var reader = new StreamReader(Console.OpenStandardInput(), Data.Utf8, false, 256)) {
                            var line = new StringBuilder(); int character;
                            while ((character = reader.Read()) >= 0 && character != '\n') { Data.Require(line.Length < 31, "code_invalid"); line.Append((char)character); }
                            code = line.ToString(); if (code.EndsWith("\r", StringComparison.Ordinal)) code = code.Substring(0, code.Length - 1);
                        }
                        var outcome = runner.Run(code, text => { }); WriteConsole(outcome.Public());
                        return outcome.State == "verified" ? 0 : outcome.State == "awaiting_server_receipt" ? 2 : 1;
                    }
                    Application.EnableVisualStyles(); Application.SetCompatibleTextRenderingDefault(false); Application.Run(new SetupForm(runner)); return 0;
                } finally { if (acquired) mutex.ReleaseMutex(); }
            }
        } catch (Exception error) {
            var failure = error as Failure; var code = failure == null ? "local_check_failed" : failure.Code;
            if (stdin) WriteConsole(new { protocol = 1, state = "stopped", code = code, message = Message(code) });
            else MessageBox.Show(Message(code), "Helpnet", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
    private static void WriteConsole(object value) {
        using (var writer = new StreamWriter(Console.OpenStandardOutput(), Data.Utf8)) { writer.WriteLine(Data.Utf8.GetString(Data.Encode(value))); writer.Flush(); }
    }
}
internal sealed class SetupForm : Form {
    private readonly Runner runner; private readonly TextBox code, status; private readonly Button start; private bool running;
    internal SetupForm(Runner value) {
        runner = value; Text = "Helpnet — установка обслуживания"; ClientSize = new Size(600, 380); FormBorderStyle = FormBorderStyle.FixedDialog; MaximizeBox = false; StartPosition = FormStartPosition.CenterScreen; Font = new Font("Segoe UI", 10);
        var title = new Label { Text = "Код от оператора Helpnet", Location = new Point(24, 22), AutoSize = true, Font = new Font("Segoe UI", 14, FontStyle.Bold) };
        var detail = new Label { Text = "Для этого ПК с уже установленным Helpnet и действующим VPN.", Location = new Point(24, 62), AutoSize = true };
        code = new TextBox { Location = new Point(24, 99), Width = 550, MaxLength = 30, CharacterCasing = CharacterCasing.Upper, Font = new Font("Consolas", 14) };
        start = new Button { Text = "Продолжить", Location = new Point(24, 147), Size = new Size(180, 36) };
        status = new TextBox { Text = "Установщик проверит код и персональный пакет перед запуском.", Location = new Point(24, 201), Size = new Size(550, 112), Multiline = true, ReadOnly = true, BorderStyle = BorderStyle.None, ScrollBars = ScrollBars.Vertical };
        Controls.AddRange(new Control[] { title, detail, code, start, status }); AcceptButton = start;
        var report = new Button { Text = "Сохранить отчёт об отказе", Location = new Point(24, 330), Size = new Size(280, 32) }; Controls.Add(report);
        report.Click += (sender, args) => {
            if (running) return;
            try {
                var reportResult = runner.ExportEvidence();
                status.Text = reportResult.Attestation ? "Отчёт об отказе проверен." : "Диагностика проверки. Этап: " + reportResult.Stage + ". Код: " + reportResult.Code + ".";
                using (var dialog = new SaveFileDialog { Filter = "Отчёт Helpnet (*.json)|*.json", FileName = (reportResult.Attestation ? "Helpnet-Recovery-" : "Helpnet-Diagnostic-") + Environment.MachineName + ".json", AddExtension = true, DefaultExt = "json" }) {
                    if (dialog.ShowDialog(this) == DialogResult.OK) { File.WriteAllBytes(dialog.FileName, reportResult.Bytes); status.Text += Environment.NewLine +
                        (reportResult.Attestation ? "Отчёт сохранён. Загрузите его в превью этого ПК: «Восстановление попытки»." : "Диагностика сохранена. Загрузите её в превью этого ПК; она не завершает задание и не разрешает новую установку."); }
                }
            } catch (Exception error) { status.Text = "Сохранение отчёта остановлено. Код: " + ReportTrace.Code(error) + ". Установка не запускалась."; }
        };
        start.Click += async (sender, args) => {
            if (running) return; running = true; start.Enabled = false; code.Enabled = false; var input = code.Text;
            try {
                var outcome = await Task.Factory.StartNew(() => runner.Run(input, text => BeginInvoke((Action)(() => status.Text = text))));
                status.Text = (outcome.State == "verified" ? "Сервер подтвердил выполнение." : outcome.State == "awaiting_server_receipt" ? outcome.NativeExitCode.HasValue ? "Локальный запуск завершён; ожидается квитанция сервера." : "Итог прежнего запуска ещё не подтверждён." : "Обслуживание остановлено: " + outcome.State) + Environment.NewLine + outcome.Message;
                if (outcome.NativeExitCode.HasValue) status.Text += Environment.NewLine + "Код локального процесса: " + outcome.NativeExitCode.Value.ToString(CultureInfo.InvariantCulture);
                start.Text = "Проверить результат";
            } catch (Exception error) { var failure = error as Failure; status.Text = Program.Message(failure == null ? "local_check_failed" : failure.Code); }
            finally { running = false; start.Enabled = true; code.Enabled = true; }
        };
        FormClosing += (sender, args) => { if (running) { args.Cancel = true; status.Text = "Идёт обслуживание. Дождитесь завершения локального процесса."; } };
    }
}
}
