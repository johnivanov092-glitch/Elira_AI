using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Net.Security;

namespace Helpnet.Bootstrap {
internal static class NativeTests {
    private static int assertions;
    private static void Check(bool condition, string label) { assertions++; if (!condition) throw new Exception(label); }
    private static void Reject(Action action, string label) { try { action(); } catch (Failure) { assertions++; return; } throw new Exception(label); }
    private static void RestoreFileAcl(string path, System.Security.AccessControl.FileSecurity before) {
        var sections = System.Security.AccessControl.AccessControlSections.Owner | System.Security.AccessControl.AccessControlSections.Group | System.Security.AccessControl.AccessControlSections.Access;
        var restored = new System.Security.AccessControl.FileSecurity(); restored.SetSecurityDescriptorSddlForm(before.GetSecurityDescriptorSddlForm(sections), sections);
        File.SetAccessControl(path, restored);
    }
    private static readonly Identity Local = new Identity { Device = "client-aaaaaaaaaaaaaaaaaaaaaaaa", Installation = new string('b', 32), Grant = new string('G', 43) };
    private const string Code = "0123456789ABCDEFGHJKMNPQRS";
    private sealed class Wire : IWire {
        internal byte[] Bytes;
        internal Dictionary<string, object> Descriptor;
        internal int Redeems, Downloads, Statuses;
        internal bool Offline;
        internal string StatusState = "awaiting_receipt";
        public Dictionary<string, object> Json(string action, Dictionary<string, object> body) {
            Check(Data.Text(body, "device") == Local.Device && Data.Text(body, "installation") == Local.Installation && Data.Text(body, "grant") == Local.Grant, "local proof");
            Check(Data.Matches(Data.Text(body, "nonce"), "[A-Za-z0-9_-]{43}"), "nonce");
            var job = new Dictionary<string, object> { { "id", Descriptor["job_id"] }, { "device", Local.Device }, { "request_id", Descriptor["package_request_id"] }, { "state", "awaiting_receipt" }, { "attempt", 0 }, { "receipts", new object[0] } };
            if (action == "redeem") { Redeems++; return Data.Parse(Data.Encode(new Dictionary<string, object> { { "protocol", 1 }, { "descriptor", Descriptor }, { "job", job } })); }
            Check(action == "status", "fixed status route"); Statuses++;
            if (Offline) throw new Failure("transport_failed");
            job["state"] = StatusState;
            return new Dictionary<string, object> { { "protocol", 1 }, { "issue", new Dictionary<string, object> { { "id", Descriptor["issue_id"] } } }, { "job", job } };
        }
        public byte[] Package(Dictionary<string, object> body, int size) { Downloads++; Check(size == Bytes.Length, "binary bound"); return Bytes; }
    }
    private sealed class FailedStart : INative {
        internal int Calls;
        public NativeResult Execute(string path, Action<int, long> started) { Calls++; throw new Failure("native_start_failed"); }
    }
    private static Wire Fixture(string kind, int exitCode, string extraEntry, bool symlink = false, string diagnostic = null) {
        var marker = diagnostic == null ? "" : "[Console]::Error.WriteLine('" + diagnostic.Replace("'", "''") + "')\r\n";
        var script = Data.Utf8.GetBytes("param([switch]$Quiet)\r\n$ErrorActionPreference='Stop'\r\n[IO.File]::AppendAllText((Join-Path $PSScriptRoot 'count.txt'),'x')\r\n[Console]::Out.WriteLine('native fixture stdout secret: " + Local.Grant + "')\r\n[Console]::Error.WriteLine('native fixture stderr secret: " + Code + "')\r\n" + marker + "exit " + exitCode + "\r\n");
        var files = new Dictionary<string, object> { { "Apply-HelpnetMaintenance.ps1", Data.Hash(script) } };
        if (extraEntry != null) files[extraEntry] = Data.Hash(new byte[] { 1 });
        var now = Data.Now;
        var operations = kind == "initial_patch" ? new[] { "registration.refresh", "module.update" } : new[] { "module.update" };
        var manifest = new Dictionary<string, object> { { "protocol", 1 }, { "device", Local.Device }, { "installation", Local.Installation }, { "kind", kind }, { "operations", operations }, { "created", now }, { "expires", now + 300 }, { "source_manifest_sha256", new string('c', 64) }, { "request_id", new string('d', 32) }, { "request_sha256", new string('e', 64) }, { "contains_credentials", false }, { "files", files } };
        var raw = Data.Encode(manifest); byte[] archive;
        using (var memory = new MemoryStream()) {
            using (var zip = new ZipArchive(memory, ZipArchiveMode.Create, true)) {
                foreach (var item in new Dictionary<string, byte[]> { { "manifest.json", raw }, { "Apply-HelpnetMaintenance.ps1", script } }) {
                    var entry = zip.CreateEntry(item.Key);
                    if (symlink && item.Key == "Apply-HelpnetMaintenance.ps1") entry.ExternalAttributes = unchecked((int)0xA1FF0000);
                    using (var stream = entry.Open()) stream.Write(item.Value, 0, item.Value.Length);
                }
                if (extraEntry != null) using (var stream = zip.CreateEntry(extraEntry).Open()) stream.WriteByte(1);
            }
            archive = memory.ToArray();
        }
        return new Wire { Bytes = archive, Descriptor = new Dictionary<string, object> { { "issue_id", "bootstrap-" + new string('f', 32) }, { "job_id", "maintenance-" + new string('a', 32) }, { "device", Local.Device }, { "installation", Local.Installation }, { "package_request_id", new string('d', 32) }, { "kind", kind }, { "operations", operations }, { "package_sha256", Data.Hash(archive) }, { "manifest_sha256", Data.Hash(raw) }, { "request_sha256", new string('e', 64) }, { "source_manifest_sha256", new string('c', 64) }, { "size", archive.Length }, { "expires_at", (double)(now + 300) }, { "code_expires_at", now + 120.125d } } };
    }
    private static NativeCapture Capture(string text) {
        var capture = new NativeCapture();
        for (var position = 0; position < text.Length; position += 17) {
            var fragment = text.Substring(position, Math.Min(17, text.Length - position)).ToCharArray();
            capture.Feed(fragment, fragment.Length);
        }
        capture.Finish(); return capture;
    }
    private static string Diagnostic(string stage = "backup_acl", string code = "foreign_owner", bool mutation = true) {
        return NativeDiagnostic.Prefix + Data.Utf8.GetString(Data.Encode(new Dictionary<string, object> { { "protocol", 1 }, { "stage", stage }, { "code", code }, { "mutation_started", mutation } }));
    }
    private static void DiagnosticTests() {
        var marker = Diagnostic();
        var good = NativeCapture.Merge(Capture("raw secret\r\n" + marker + "\r\n"), Capture("stderr secret"), 1);
        Check(good != null && good.Stage == "backup_acl" && good.Code == "foreign_owner" && good.MutationStarted, "chunked allowlisted marker accepted");
        Check(NativeCapture.Merge(Capture(""), Capture(Diagnostic("complete", "ok", false)), 0) != null, "successful final marker accepted");
        Check(NativeCapture.Merge(Capture(marker), Capture(""), 0) == null, "marker cannot override native exit zero");
        Check(NativeCapture.Merge(Capture(Diagnostic("complete", "ok")), Capture(""), 1) == null, "ok marker cannot conceal native failure");
        Check(NativeCapture.Merge(Capture(marker + "\n" + marker), Capture(""), 1) == null, "duplicate marker in one stream unknown");
        Check(NativeCapture.Merge(Capture(marker), Capture(marker), 1) == null, "duplicate marker across streams unknown");
        Check(NativeCapture.Merge(Capture("raw " + Local.Grant), Capture("no marker"), 1) == null, "old output remains unknown");
        var malformed = new[] {
            "{", "[]", "null", "{\"protocol\":1}",
            "{\"protocol\":1,\"stage\":\"backup_acl\",\"code\":\"foreign_owner\",\"mutation_started\":false,\"secret\":\"" + Local.Grant + "\"}",
            "{\"protocol\":1,\"protocol\":1,\"stage\":\"backup_acl\",\"code\":\"foreign_owner\",\"mutation_started\":false}",
            "{\"protocol\":1,\"pro\\u0074ocol\":1,\"stage\":\"backup_acl\",\"code\":\"foreign_owner\",\"mutation_started\":false}",
            "{\"protocol\":1.0,\"stage\":\"backup_acl\",\"code\":\"foreign_owner\",\"mutation_started\":false}",
            "{\"protocol\":1,\"stage\":\"backup_acl\",\"code\":\"foreign_owner\",\"mutation_started\":\"false\"}",
            "{\"protocol\":1,\"stage\":\"backup_acl\",\"code\":\"foreign_owner\",\"mutation_started\":null}",
            "{\"protocol\":1,\"stage\":\"" + Local.Grant + "\",\"code\":\"foreign_owner\",\"mutation_started\":false}",
            "{\"protocol\":1,\"stage\":\"backup_acl\",\"code\":\"" + Local.Grant + "\",\"mutation_started\":false}",
            "{\"protocol\":1,\"stage\":\"backup_acl\",\"code\":\"ok\",\"mutation_started\":false}",
            new string('x', 5000), new string(' ', 2100) + "{}"
        };
        foreach (var payload in malformed) {
            Check(NativeCapture.Merge(Capture(NativeDiagnostic.Prefix + payload), Capture(""), 1) == null, "malformed marker rejected");
            Check(NativeCapture.Merge(Capture(NativeDiagnostic.Prefix + payload + "\n" + marker), Capture(""), 1) == null, "malformed marker poisons later valid marker");
        }
        var excess = Capture(new string('x', 1048577) + "\n" + marker);
        Check(!excess.Complete && NativeCapture.Merge(excess, Capture(""), 1) == null, "output bound invalidates diagnostic while draining");
    }
    private static void RecoveryReportTests(string root) {
        FailureReport.AbsentTask(); Check(true, "real Task Scheduler query confirms absent module task");
        var fixture = Path.Combine(root, "report"); var folder = Path.Combine(fixture, "attempt");
        var registration = Path.Combine(fixture, "ProgramFiles", "Helpnet", "EliraRegistration"); var data = Path.Combine(fixture, "ProgramData");
        var request = new string('d', 32); var now = Data.Now;
        var worker = Data.Utf8.GetBytes("reviewed-worker"); var platform = Data.Utf8.GetBytes("reviewed-platform");
        var workerSha = Data.Hash(worker); var platformSha = Data.Hash(platform);
        var metadata = new Dictionary<string, object> { { "device", Local.Device }, { "package_id", new string('a', 64) }, { "worker_sha256", workerSha }, { "platform_sha256", platformSha } };
        var context = new Dictionary<string, object> { { "protocol", 1 }, { "purpose", "initial_patch" }, { "device", Local.Device }, { "expected_installation", Local.Installation }, { "request_id", request } };
        var contextBytes = Data.Encode(context);
        var metadataBytes = Data.Encode(metadata); var files = new Dictionary<string, object> { { "metadata/metadata-update.json", Data.Hash(metadataBytes) }, { "context.json", Data.Hash(contextBytes) } };
        Guard.Write(Path.Combine(folder, "package", "context.json"), contextBytes);
        Guard.Write(Path.Combine(folder, "package", "metadata", "metadata-update.json"), metadataBytes);
        var manifest = new Dictionary<string, object> { { "request_id", request }, { "device", Local.Device }, { "request_sha256", new string('e', 64) }, { "files", files } };
        var manifestBytes = Data.Encode(manifest); Guard.Write(Path.Combine(folder, "package", "manifest.json"), manifestBytes);
        Guard.Write(Path.Combine(registration, "Register-HelpnetElira.ps1"), worker); Guard.Write(Path.Combine(registration, "Get-HelpnetPlatform.ps1"), platform);
        Guard.Write(Path.Combine(registration, "registration-status.txt"), Data.Utf8.GetBytes("registered\r\n"));
        var paths = new[] { Path.Combine(registration, "elira-registration.json"), Path.Combine(registration, "installation.id"), Path.Combine(registration, "owns-ssh.json"),
            Path.Combine(registration, "host_ed25519"), Path.Combine(registration, "host_ed25519.pub"), Path.Combine(data, "Helpnet", "client.json"), Path.Combine(data, "ssh", "sshd_config"),
            Path.Combine(data, "Helpnet", "VPN", "Helpnet-Client.conf"), Path.Combine(data, "Helpnet", "State", "original-rustdesk.json") };
        var preserved = new Dictionary<string, object>();
        foreach (var path in paths) { var bytes = Data.Utf8.GetBytes("sensitive fixture " + Local.Grant + path); Guard.Write(path, bytes); preserved[path] = Data.Hash(bytes); }
        var before = Data.Utf8.GetBytes("before-worker"); Guard.Write(Path.Combine(registration, "MetadataUpdate", "Register-HelpnetElira.before.ps1"), before);
        var receipt = new Dictionary<string, object> { { "schema", 1 }, { "status", "failed" }, { "phase", "worker_replaced" }, { "device", Local.Device }, { "package_id", metadata["package_id"] },
            { "worker_sha256", workerSha }, { "old_worker_sha256", Data.Hash(before) }, { "preserved", preserved } };
        Guard.Write(Path.Combine(registration, "MetadataUpdate", "receipt.json"), Data.Encode(receipt));
        var prepared = new Dictionary<string, object> { { "phase", "prepared" }, { "request_id", request }, { "device", Local.Device }, { "manifest_sha256", Data.Hash(manifestBytes) }, { "request_sha256", new string('e', 64) } };
        Guard.Write(Path.Combine(data, "Helpnet", "State", "MaintenanceUpgrade", request, "journal.json"), Data.Encode(prepared));
        var legacy = Path.Combine(data, "Helpnet", "Backup", "legacy-renew-" + request); var credential = Data.Utf8.GetBytes(new string('K', 43));
        var migration = new Dictionary<string, object> { { "phase", "archived" }, { "request_id", request }, { "device", Local.Device }, { "installation", Local.Installation },
            { "config_sha256", preserved[paths[0]] }, { "credential_sha256", Data.Hash(credential) } };
        Guard.Write(Path.Combine(legacy, "migration.json"), Data.Encode(migration));
        Guard.Write(Path.Combine(legacy, "credential.dpapi"), System.Security.Cryptography.ProtectedData.Protect(credential, null, System.Security.Cryptography.DataProtectionScope.LocalMachine));
        var descriptor = new Dictionary<string, object> { { "package_request_id", request }, { "kind", "initial_patch" }, { "job_id", "maintenance-" + new string('a', 32) },
            { "manifest_sha256", Data.Hash(manifestBytes) }, { "request_sha256", new string('e', 64) }, { "package_sha256", new string('f', 64) }, { "source_manifest_sha256", new string('c', 64) } };
        var attempt = new Dictionary<string, object> { { "device", Local.Device }, { "installation", Local.Installation }, { "native_started", true }, { "capture_complete", true },
            { "native_exit_code", 1 }, { "native_pid", Int32.MaxValue }, { "native_started_at", now - 4 }, { "native_process_started_at", now - 3 }, { "native_finished_at", now - 2 },
            { "descriptor", descriptor }, { "job_id", descriptor["job_id"] }, { "native_diagnostic", NativeDiagnostic.Parse(Diagnostic("metadata_update").Substring(NativeDiagnostic.Prefix.Length)).Public() } };
        Guard.Write(Path.Combine(folder, "attempt.json"), Data.Encode(attempt));
        var report = FailureReport.Collect(Local, folder, registration, data, false); var encoded = Data.Utf8.GetString(Data.Encode(report));
        Check(Data.Number(report, "protocol") == 3 && Data.Text(report, "metadata_package_id") == new string('a', 64), "retained partial failure report generated");
        Check(!encoded.Contains(Local.Grant) && !encoded.Contains(new string('K', 43)) && !encoded.Contains("sensitive fixture") && !encoded.Contains(fixture), "report excludes credentials and private file paths");
        Guard.Write(paths[1], Data.Utf8.GetBytes("drift")); Reject(() => FailureReport.Collect(Local, folder, registration, data, false), "preserved identity drift refuses report");
        Guard.Write(paths[1], Data.Utf8.GetBytes("sensitive fixture " + Local.Grant + paths[1]));
        Guard.DirectoryPrivate(Path.Combine(Path.GetDirectoryName(registration), "Maintenance"));
        Reject(() => FailureReport.Collect(Local, folder, registration, data, false), "existing module refuses prebootstrap report");
        Directory.Delete(Path.Combine(Path.GetDirectoryName(registration), "Maintenance"));
        Check(RecoveryDiagnostic.Target("JAN-PC", RecoveryDiagnostic.TargetDevice) && !RecoveryDiagnostic.Target("OTHER", RecoveryDiagnostic.TargetDevice)
            && !RecoveryDiagnostic.Target("JAN-PC", Local.Device), "diagnostic target requires both exact host and device");
        var diagnostic = RecoveryDiagnostic.Inspect(Local, fixture, registration, data, false);
        Check(Data.Text(diagnostic, "kind") == "helpnet-recovery-diagnostic" && Data.Text(diagnostic, "code") == "checks_passed" && Data.Number(diagnostic, "protocol") == 1
            && !(bool)diagnostic["operator_attestation"] && !(bool)diagnostic["installer_executed"] && Data.Number(diagnostic, "network_requests") == 0, "diagnostic is never an attestation or installer action");
        var preparedPath = Path.Combine(data, "Helpnet", "State", "MaintenanceUpgrade", request, "journal.json");
        File.Move(preparedPath, preparedPath + ".fixture-before");
        diagnostic = RecoveryDiagnostic.Inspect(Local, fixture, registration, data, false);
        Check(Data.Text(diagnostic, "stage") == "prepared_journal" && Data.Text(diagnostic, "code") == "file_missing", "missing prepared journal has exact typed stage and reason");
        var safeDiagnostic = Data.Utf8.GetString(Data.Encode(diagnostic));
        Check(!safeDiagnostic.Contains(Local.Grant) && !safeDiagnostic.Contains(fixture) && !safeDiagnostic.Contains("sensitive fixture") && !safeDiagnostic.Contains("credential_sha256"), "failure diagnostic exposes no secret, path or attestation proof");
        File.Move(preparedPath + ".fixture-before", preparedPath);
        var originalAcl = File.GetAccessControl(paths[2]); var changedAcl = File.GetAccessControl(paths[2]);
        changedAcl.AddAccessRule(new System.Security.AccessControl.FileSystemAccessRule(new System.Security.Principal.SecurityIdentifier("S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"),
            System.Security.AccessControl.FileSystemRights.FullControl, System.Security.AccessControl.AccessControlType.Allow));
        File.SetAccessControl(paths[2], changedAcl);
        Reject(() => Guard.ReadOwned(paths[2], 1048576), "generic owned reader retains its strict original trust");
        FailureReport.HashPreservedFile(paths[2], Data.Text(preserved, paths[2]), registration, data);
        diagnostic = RecoveryDiagnostic.Inspect(Local, fixture, registration, data, false);
        Check(Data.Text(diagnostic, "code") == "checks_passed", "scoped preserved hash matches original producer TrustedInstaller policy");
        var aclRows = (object[])Data.Object(diagnostic["snapshots"])["preserved_file_acls"];
        Check(aclRows.Length == 9, "all nine fixed file roles reported in one diagnostic");
        var role = aclRows.Select(Data.Object).Single(item => Data.Text(item, "role") == "ssh_ownership");
        Check(!(bool)role["csharp_read_owned_acl_allowed"] && Data.Utf8.GetString(Data.Encode(role)).Contains("trusted_installer"), "exact refused role and bounded service SID category retained");
        RestoreFileAcl(paths[2], originalAcl);
        var currentSid = System.Security.Principal.WindowsIdentity.GetCurrent().User;
        var currentAcl = File.GetAccessControl(paths[2]); currentAcl.SetOwner(currentSid);
        currentAcl.AddAccessRule(new System.Security.AccessControl.FileSystemAccessRule(currentSid, System.Security.AccessControl.FileSystemRights.FullControl, System.Security.AccessControl.AccessControlType.Allow));
        File.SetAccessControl(paths[2], currentAcl);
        FailureReport.HashPreservedFile(paths[2], Data.Text(preserved, paths[2]), registration, data);
        Check(true, "scoped preserved hash accepts the current elevated owner and writer just like PS updater");
        RestoreFileAcl(paths[2], originalAcl);
        var usersAcl = File.GetAccessControl(paths[2]);
        usersAcl.AddAccessRule(new System.Security.AccessControl.FileSystemAccessRule(new System.Security.Principal.SecurityIdentifier("S-1-5-32-545"), System.Security.AccessControl.FileSystemRights.Write, System.Security.AccessControl.AccessControlType.Allow));
        File.SetAccessControl(paths[2], usersAcl);
        Reject(() => FailureReport.HashPreservedFile(paths[2], Data.Text(preserved, paths[2]), registration, data), "Users write remains forbidden for preserved hashes");
        RestoreFileAcl(paths[2], originalAcl);
        var foreignAcl = new System.Security.AccessControl.FileSecurity(); foreignAcl.SetOwner(new System.Security.Principal.SecurityIdentifier("S-1-5-19"));
        Reject(() => FailureReport.AssertPreservedAcl(foreignAcl, currentSid.Value), "foreign service owner remains forbidden");
        Reject(() => FailureReport.HashPreservedFile(Path.Combine(registration, "foreign.json"), new string('a', 64), registration, data), "path outside exact nine roles remains forbidden");
        Reject(() => FailureReport.HashPreservedFile(paths[2], "bad", registration, data), "malformed preserved digest remains forbidden");
        Reject(() => FailureReport.HashPreservedFile(paths[2], new string('0', 64), registration, data), "preserved bytes must match retained exact digest");
        var actualRegistration = registration + ".fixture-real"; Directory.Move(registration, actualRegistration);
        var linkStart = new System.Diagnostics.ProcessStartInfo(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), "cmd.exe"), "/c mklink /J \"" + registration + "\" \"" + actualRegistration + "\"") {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true
        };
        using (var linkProcess = System.Diagnostics.Process.Start(linkStart)) { linkProcess.StandardOutput.BaseStream.CopyTo(Stream.Null); linkProcess.StandardError.BaseStream.CopyTo(Stream.Null); linkProcess.WaitForExit(); Check(linkProcess.ExitCode == 0, "private fixture junction created"); }
        Reject(() => FailureReport.HashPreservedFile(paths[2], Data.Text(preserved, paths[2]), registration, data), "reparse ancestor remains forbidden even with exact preserved hash");
        Directory.Delete(registration); Directory.Move(actualRegistration, registration);
        var noCalls = new FailedStart(); var noWire = Fixture("initial_patch", 1, null);
        var exportRunner = new Runner(Local, noWire, noCalls, fixture);
        var exported = exportRunner.ExportEvidenceAt(registration, data, false);
        Check(exported.Attestation && Data.Number(Data.Parse(exported.Bytes), "protocol") == 3, "full UI export path produces checked report on fixture: " + exported.Stage + "/" + exported.Code);
        File.Move(preparedPath, preparedPath + ".fixture-before");
        exported = exportRunner.ExportEvidenceAt(registration, data, false);
        var fallback = Data.Parse(exported.Bytes);
        Check(!exported.Attestation && exported.Stage == "prepared_journal" && exported.Code == "file_missing" && Data.Text(fallback, "kind") == "helpnet-recovery-diagnostic", "full UI export always returns typed diagnostic instead of generic failure");
        Check(noCalls.Calls == 0 && noWire.Redeems == 0 && noWire.Downloads == 0 && noWire.Statuses == 0, "report export never dispatches native or network executor");
        File.Move(preparedPath + ".fixture-before", preparedPath);

        // A new retry failed in metadata preflight. Its prepared journal and
        // package are NEW, while failed metadata, worker/platform and seed remain OLD.
        var previousRequest = request; var retryRequest = new string('9', 32);
        var oldReceiptBytes = Guard.Read(Path.Combine(registration, "MetadataUpdate", "receipt.json"), 32768);
        var recovery = new Dictionary<string, object> { { "package_id", metadata["package_id"] }, { "receipt_sha256", Data.Hash(oldReceiptBytes) },
            { "worker_sha256", workerSha }, { "platform_sha256", platformSha } };
        metadata["package_id"] = new string('1', 64); metadata["worker_sha256"] = Data.Hash(Data.Utf8.GetBytes("next-worker"));
        metadata["platform_sha256"] = Data.Hash(Data.Utf8.GetBytes("next-platform")); metadata["recovery"] = recovery;
        context["request_id"] = retryRequest; context["previous_initial_request_id"] = previousRequest; context["previous_initial_credential_sha256"] = Data.Hash(credential);
        manifest["request_id"] = retryRequest; descriptor["package_request_id"] = retryRequest;
        descriptor["job_id"] = "maintenance-" + new string('8', 32); attempt["job_id"] = descriptor["job_id"];
        prepared["request_id"] = retryRequest;
        Action refreshRetry = () => {
            metadataBytes = Data.Encode(metadata); contextBytes = Data.Encode(context);
            files["metadata/metadata-update.json"] = Data.Hash(metadataBytes); files["context.json"] = Data.Hash(contextBytes);
            Guard.Write(Path.Combine(folder, "package", "metadata", "metadata-update.json"), metadataBytes);
            Guard.Write(Path.Combine(folder, "package", "context.json"), contextBytes);
            manifestBytes = Data.Encode(manifest); Guard.Write(Path.Combine(folder, "package", "manifest.json"), manifestBytes);
            descriptor["manifest_sha256"] = Data.Hash(manifestBytes); prepared["manifest_sha256"] = Data.Hash(manifestBytes);
            Guard.Write(Path.Combine(folder, "attempt.json"), Data.Encode(attempt));
            Guard.Write(Path.Combine(data, "Helpnet", "State", "MaintenanceUpgrade", retryRequest, "journal.json"), Data.Encode(prepared));
        };
        refreshRetry();
        exported = exportRunner.ExportEvidenceAt(registration, data, false); var retryReport = Data.Parse(exported.Bytes);
        Check(exported.Attestation && Data.Number(retryReport, "protocol") == 4 && Data.Text(retryReport, "reason") == "metadata_recovery_preflight_failed", "full existing UI exports truthful retry preflight report");
        Check(Data.Text(retryReport, "request_id") == retryRequest && Data.Text(retryReport, "previous_initial_request_id") == previousRequest
            && Data.Text(retryReport, "manifest_sha256") == Data.Hash(manifestBytes) && Data.Text(retryReport, "metadata_package_id") == new string('a', 64)
            && Data.Text(retryReport, "worker_sha256") == workerSha && Data.Text(retryReport, "platform_sha256") == platformSha
            && Data.Text(retryReport, "credential_sha256") == Data.Hash(credential), "new attempt pins and old retained metadata/seed remain distinct");
        var retryObservations = Data.Object(retryReport["observations"]);
        Check(retryObservations.ContainsKey("worker_and_platform_match_recovery") && !retryObservations.ContainsKey("worker_and_platform_match_package"), "retry never claims new metadata was installed");
        Check(!Data.Utf8.GetString(exported.Bytes).Contains(Local.Grant) && !Data.Utf8.GetString(exported.Bytes).Contains(fixture), "retry report excludes credentials and paths");
        recovery.Remove("receipt_sha256"); refreshRetry(); Reject(() => FailureReport.Collect(Local, folder, registration, data, false), "missing recovery pin refuses retry attestation");
        recovery["receipt_sha256"] = "malformed"; refreshRetry(); Reject(() => FailureReport.Collect(Local, folder, registration, data, false), "malformed recovery pin refuses retry attestation");
        recovery["receipt_sha256"] = new string('0', 64); refreshRetry(); Reject(() => FailureReport.Collect(Local, folder, registration, data, false), "changed receipt proof refuses retry attestation");
        recovery["receipt_sha256"] = Data.Hash(oldReceiptBytes); refreshRetry();
        Guard.Write(Path.Combine(registration, "Register-HelpnetElira.ps1"), Data.Utf8.GetBytes("unexpected-worker"));
        Reject(() => FailureReport.Collect(Local, folder, registration, data, false), "changed retained worker refuses retry attestation");
        Guard.Write(Path.Combine(registration, "Register-HelpnetElira.ps1"), worker);
        context["previous_initial_credential_sha256"] = new string('0', 64); refreshRetry();
        Reject(() => FailureReport.Collect(Local, folder, registration, data, false), "changed expected previous credential refuses retry attestation");
        context["previous_initial_credential_sha256"] = Data.Hash(credential); refreshRetry();
        File.Move(Path.Combine(legacy, "migration.json"), Path.Combine(legacy, "migration.json.fixture-before"));
        exported = exportRunner.ExportEvidenceAt(registration, data, false);
        Check(!exported.Attestation && exported.Stage == "migration_journal" && exported.Code == "file_missing", "missing previous migration refuses retry attestation with typed diagnostic");
        File.Move(Path.Combine(legacy, "migration.json.fixture-before"), Path.Combine(legacy, "migration.json"));
        var failedTrace = new ReportTrace(); metadata.Remove("recovery"); refreshRetry();
        Reject(() => FailureReport.Collect(Local, folder, registration, data, false, failedTrace), "old receipt without new recovery proof refuses attestation");
        Check(Data.Number(failedTrace.Checks, "failed_native_exit_code") == 1
            && Data.Text(Data.Object(failedTrace.Checks["failed_native_diagnostic"]), "stage") == "metadata_update", "cached native marker survives report binding refusal");
        metadata["recovery"] = recovery; refreshRetry();
        // After a retry replaces the worker but fails later, protocol3 still
        // resolves the retained original migration and checks its expected seed.
        worker = Data.Utf8.GetBytes("next-worker"); platform = Data.Utf8.GetBytes("next-platform");
        Guard.Write(Path.Combine(registration, "Register-HelpnetElira.ps1"), worker); Guard.Write(Path.Combine(registration, "Get-HelpnetPlatform.ps1"), platform);
        receipt["package_id"] = metadata["package_id"]; receipt["worker_sha256"] = Data.Hash(worker);
        Guard.Write(Path.Combine(registration, "MetadataUpdate", "receipt.json"), Data.Encode(receipt));
        exported = exportRunner.ExportEvidenceAt(registration, data, false);
        Check(exported.Attestation && Data.Number(Data.Parse(exported.Bytes), "protocol") == 3, "ordinary current metadata failure reuses previous migration with expected credential");
        Check(noCalls.Calls == 0 && noWire.Redeems == 0 && noWire.Downloads == 0 && noWire.Statuses == 0, "both report branches remain entirely read only");
    }
    private static int Main(string[] args) {
        try {
            Console.OutputEncoding = Data.Utf8;
            Check(!Program.FrameworkSupported(461807), "below Framework 4.7.2 rejected");
            Check(Program.FrameworkSupported(461808), "Framework 4.7.2 admitted");
            Check(Program.FrameworkSupported(528040), "Framework 4.8 admitted");
            var framework = (System.Runtime.Versioning.TargetFrameworkAttribute)Attribute.GetCustomAttribute(System.Reflection.Assembly.GetExecutingAssembly(), typeof(System.Runtime.Versioning.TargetFrameworkAttribute));
            Check(framework.FrameworkName == ".NETFramework,Version=v4.7.2", "declared Framework floor");
            Check(Program.Message("busy")[0] == '\u0423', "Russian source decoded as UTF8");
            var root = args[0]; Guard.DirectoryPrivate(root);
            DiagnosticTests();
            RecoveryReportTests(root);
            Check(Data.Code(Code) == Code, "raw code");
            Check(Data.Code("01234-56789-abcde-fghjk-mnpqrs") == Code, "grouped lowercase code");
            foreach (var code in new[] { " " + Code, Code + " ", "I123456789ABCDEFGHJKMNPQRSTV", "8123456789ABCDEFGHJKMNPQRSTV", "01234--56789-ABCDE-FGHJK-MNPQRSTV", Code.Substring(1), Code + "0" }) Reject(() => Data.Code(code), "bad code");
            Reject(() => Data.Code(Code.Replace('S', '\u017f')), "non ASCII case mapping");
            var epoch = Data.Parse(Data.Utf8.GetBytes("{\"expires\":1794161077.7420933}"));
            Check(Math.Abs(Data.Epoch(epoch, "expires") - 1794161077.7420933d) < 0.000001d, "fractional JSON epoch preserved below microsecond precision");
            Reject(() => Data.Number(epoch, "expires"), "integer contract separate");
            Check(!PrivateTls.Certificate(new string('a', 64), null, null, SslPolicyErrors.None), "missing certificate");
            var config = TransportConfig.Load(); Check(config.Origin == "https://10.203.77.2:8743", "embedded fixed transport");
            var wire = Fixture("recovery", 7, null);
            // A job may cap the immutable manifest deadline without rewriting it.
            wire.Descriptor["expires_at"] = Data.Epoch(wire.Descriptor, "expires_at") - 0.375d;
            var folder = Path.Combine(root, "native-recovery");
            var runner = new Runner(Local, wire, new PowerShellNative(), folder);
            var result = runner.Run(Code, text => { });
            Check(result.NativeExitCode == 7, "real process exit");
            Check(result.Diagnostic == null && result.Message.Contains("недоступна"), "legacy native failure has no fabricated diagnostic");
            var count = Path.Combine(folder, Data.Hash(Data.Utf8.GetBytes(Code)), "package", "count.txt");
            Check(File.ReadAllText(count) == "x", "one real native attempt");
            var second = runner.Run(Code, text => { });
            Check(second.NativeExitCode == 7 && wire.Redeems == 1 && wire.Downloads == 1 && File.ReadAllText(count) == "x", "repeat status only");
            wire.StatusState = "cancel_requested";
            Check(runner.Run(Code, text => { }).State == "native_failed", "cancel pending preserves native failure");
            wire.StatusState = "verified";
            var verified = runner.Run(Code, text => { });
            Check(verified.State == "verified" && verified.NativeExitCode == 7 && verified.ServerJob != null, "server job and native outcome remain separate");
            var journal = Data.Utf8.GetString(File.ReadAllBytes(Path.Combine(folder, Data.Hash(Data.Utf8.GetBytes(Code)), "attempt.json")));
            Check(!journal.Contains(Code) && !journal.Contains(Local.Grant), "no persisted secret");
            Check(!journal.Contains("native fixture stdout") && !journal.Contains("native fixture stderr"), "raw output is never persisted");
            var diagnosticsWire = Fixture("initial_patch", 1, null, diagnostic: Diagnostic());
            var diagnosticsFolder = Path.Combine(root, "diagnostics");
            var diagnosticsRunner = new Runner(Local, diagnosticsWire, new PowerShellNative(), diagnosticsFolder);
            var diagnosticsFirst = diagnosticsRunner.Run(Code, text => { });
            Check(diagnosticsFirst.Diagnostic != null && diagnosticsFirst.Diagnostic.Stage == "backup_acl" && diagnosticsFirst.Message.Contains("foreign_owner"), "real stderr marker displayed");
            var diagnosticsCount = Path.Combine(diagnosticsFolder, Data.Hash(Data.Utf8.GetBytes(Code)), "package", "count.txt");
            var diagnosticsJournal = Path.Combine(diagnosticsFolder, Data.Hash(Data.Utf8.GetBytes(Code)), "attempt.json");
            var saved = Data.Parse(Guard.Read(diagnosticsJournal, 32768));
            Check(NativeDiagnostic.FromAttempt(saved) != null && Data.Number(saved, "native_exit_code") == 1 && Data.Number(saved, "native_finished_at") >= Data.Number(saved, "native_started_at"), "diagnostic saved with true native outcome");
            var replay = diagnosticsRunner.Run(Code, text => { });
            Check(replay.Diagnostic != null && replay.Diagnostic.Stage == "backup_acl" && diagnosticsWire.Downloads == 1 && diagnosticsWire.Redeems == 1 && File.ReadAllText(diagnosticsCount) == "x", "replay preserves diagnostic without native execution");
            diagnosticsWire.Offline = true;
            var offlineReplay = diagnosticsRunner.Run(Code, text => { });
            Check(offlineReplay.Diagnostic != null && offlineReplay.NativeExitCode == 1 && offlineReplay.State == "native_failed" && File.ReadAllText(diagnosticsCount) == "x", "offline replay retains local diagnostic without execution");
            var publicDiagnostic = Data.Utf8.GetString(Data.Encode(offlineReplay.Public()));
            Check(!publicDiagnostic.Contains(Local.Grant) && !publicDiagnostic.Contains(Code) && !publicDiagnostic.Contains("native fixture"), "public result contains no raw output or secrets");
            saved["native_diagnostic"] = new Dictionary<string, object> { { "protocol", 1 }, { "stage", Local.Grant }, { "code", "foreign_owner" }, { "mutation_started", false } };
            Guard.Write(diagnosticsJournal, Data.Encode(saved));
            Check(diagnosticsRunner.Run(Code, text => { }).Diagnostic == null && File.ReadAllText(diagnosticsCount) == "x", "invalid saved diagnostic cannot leak or trigger replay");
            saved.Remove("native_diagnostic"); Guard.Write(diagnosticsJournal, Data.Encode(saved));
            Check(diagnosticsRunner.Run(Code, text => { }).Diagnostic == null && File.ReadAllText(diagnosticsCount) == "x", "old journal without marker remains status only");
            var initial = Fixture("initial_patch", 0, null); var initialFolder = Path.Combine(root, "native-initial");
            var initialRunner = new Runner(Local, initial, new PowerShellNative(), initialFolder);
            Check(initialRunner.Run(Code, text => { }).NativeExitCode == 0, "absent module initial fixture");
            Check(!Directory.Exists(Path.Combine(root, "Maintenance")), "fixture did not install real module");
            var start = new FailedStart(); var crash = Fixture("recovery", 0, null);
            var crashRunner = new Runner(Local, crash, start, Path.Combine(root, "crash"));
            Reject(() => crashRunner.Run(Code, text => { }), "start failure");
            crashRunner.Run(Code, text => { }); Check(start.Calls == 1 && crash.Downloads == 1, "persist before start stops retry");
            foreach (var malicious in new[] { "../escape.ps1", "module/evil.ps1", "apply-helpnetmaintenance.ps1", "Apply-HelpnetMaintenance.ps1" }) {
                var bad = Fixture("recovery", 0, malicious);
                Reject(() => PackageFiles.Extract(bad.Bytes, bad.Descriptor, Local, Path.Combine(root, "bad")), "unsafe zip");
            }
            var link = Fixture("recovery", 0, null, true);
            Reject(() => PackageFiles.Extract(link.Bytes, link.Descriptor, Local, Path.Combine(root, "symlink")), "symlink ZIP member");
            Reject(() => Data.Read(new MemoryStream(new byte[4]), 3), "bounded stream");
            var changed = Fixture("recovery", 0, null); changed.Bytes[changed.Bytes.Length - 1] ^= 1;
            Reject(() => PackageFiles.Extract(changed.Bytes, changed.Descriptor, Local, Path.Combine(root, "changed")), "raw ZIP SHA");
            var expired = Fixture("recovery", 0, null); expired.Descriptor["expires_at"] = Data.Now - 1;
            Reject(() => PackageFiles.Descriptor(expired.Descriptor, Local), "expiry");
            var extended = Fixture("recovery", 0, null); extended.Descriptor["expires_at"] = Data.Epoch(extended.Descriptor, "expires_at") + 1;
            Reject(() => PackageFiles.Extract(extended.Bytes, extended.Descriptor, Local, Path.Combine(root, "extended")), "descriptor cannot extend manifest deadline");
            var wrong = Fixture("recovery", 0, null); wrong.Descriptor["installation"] = new string('c', 32);
            Reject(() => PackageFiles.Descriptor(wrong.Descriptor, Local), "foreign installation");
            var offline = Fixture("recovery", 0, null); offline.Offline = true;
            var offlineRunner = new Runner(Local, offline, new PowerShellNative(), Path.Combine(root, "offline"));
            Check(offlineRunner.Run(Code, text => { }).State == "awaiting_server_receipt", "exit zero without receipt is not verified");
            var untrusted = Path.Combine(root, "untrusted"); Directory.CreateDirectory(untrusted);
            var acl = Directory.GetAccessControl(untrusted);
            acl.AddAccessRule(new System.Security.AccessControl.FileSystemAccessRule(new System.Security.Principal.SecurityIdentifier("S-1-1-0"), System.Security.AccessControl.FileSystemRights.ReadData, System.Security.AccessControl.AccessControlType.Allow));
            Directory.SetAccessControl(untrusted, acl);
            Reject(() => Guard.Path(untrusted, true), "untrusted inherited ACL");
            Console.WriteLine("native assertions=" + assertions); return 0;
        } catch (Exception error) { Console.Error.WriteLine(error.ToString()); return 1; }
    }
}
}
