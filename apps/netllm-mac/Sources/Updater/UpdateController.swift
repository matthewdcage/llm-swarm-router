import AppKit
import CryptoKit
import Foundation
import Observation

extension Notification.Name {
    static let netllmUpdateStateDidChange = Notification.Name("NetllmUpdateStateDidChange")
}

struct GitHubRelease: Sendable, Equatable {
    let version: String
    let downloadURL: URL
    let assetName: String
    let assetSize: Int
    let sha256URL: URL?
    let releaseNotesURL: URL
    /// False when the release exists but has no macOS DMG — downloadURL points at the release page.
    let hasDMGAsset: Bool
    let publishedAt: Date?

    /// Both the DMG and its checksum are attached. `release.yml` attaches them
    /// 6 to 25 minutes *after* the release is published, so a release without
    /// them is normally one that is still building, not a manual download.
    var isInstallable: Bool { hasDMGAsset && sha256URL != nil }

    /// How long after publication a missing download is still expected to turn
    /// up (the longest real gap includes someone re-running a lost build).
    /// Mirrors `PENDING_WINDOW_SECONDS` in netllm_core/update.py; pinned by
    /// tests/test_update.py.
    static let pendingWindowSeconds: TimeInterval = 21600

    func isStillBeingPrepared(now: Date = Date()) -> Bool {
        guard !isInstallable, let publishedAt else { return false }
        return now.timeIntervalSince(publishedAt) < Self.pendingWindowSeconds
    }
}

@MainActor
@Observable
final class UpdateController {
    static let shared = UpdateController()

    enum UpdateState: Equatable {
        case idle
        case checking
        /// Newer release whose DMG or checksum is not attached yet. Not an
        /// offer: no badge, and "Check for Updates…" stays in the menu.
        case pending(GitHubRelease)
        case available(GitHubRelease)
        case downloading(progress: Double?)
        case readyToInstall(localDMG: URL, release: GitHubRelease)
        case installing
        case failed(String)
    }

    private(set) var state: UpdateState = .idle

    private let preferredAssetName = "llm-swarm-router.dmg"
    private var pollTask: Task<Void, Never>?
    private var server: ServerProcess?
    private let latestRelease: (_ userAgent: String) async -> GitHubRelease?
    private let automaticChecksEnabled: () -> Bool
    private let pollSleep: (TimeInterval) async throws -> Void
    private let showAlert: (_ title: String, _ text: String, _ style: NSAlert.Style) -> Void
    private var activeDownloader: UpdateDownloader?
    private var activeDownloadRelease: GitHubRelease?
    private var downloadTask: Task<Void, Never>?

    private static let downloadTimeoutSeconds: UInt64 = 900 // 15 minutes
    static let pollIntervalSeconds: TimeInterval = 3600
    /// While a release is still being prepared. The agent's dashboard uses the
    /// same cadence (`UPDATE_PENDING_POLL_MS`).
    static let pendingPollIntervalSeconds: TimeInterval = 600

    /// The parameters exist for tests; the app uses `shared`.
    init(
        latestRelease: @escaping (_ userAgent: String) async -> GitHubRelease? = {
            await ReleasesChecker().latestRelease(userAgent: $0)
        },
        automaticChecksEnabled: @escaping () -> Bool = {
            AppConfig.load().checkForUpdatesAutomatically
        },
        pollSleep: @escaping (TimeInterval) async throws -> Void = {
            try await Task.sleep(for: .seconds($0))
        },
        showAlert: ((_ title: String, _ text: String, _ style: NSAlert.Style) -> Void)? = nil
    ) {
        self.latestRelease = latestRelease
        self.automaticChecksEnabled = automaticChecksEnabled
        self.pollSleep = pollSleep
        self.showAlert = showAlert ?? Self.runAlert
    }

    private var cacheDirectory: URL {
        let base = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first!
        return base.appendingPathComponent("com.netllm.mac/updates", isDirectory: true)
    }

    private var currentVersion: String {
        Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "0.0.0"
    }

    private var userAgent: String {
        "netllm/\(currentVersion)"
    }

    /// Same ordering as the agent (`compare_versions`), pinned by
    /// tests/contract/version-ordering.json. `String.compare(.numeric)` treated
    /// `0.5.3` vs `0.5.3.0` as different releases and has no notion of
    /// prerelease labels.
    private func isNewer(_ release: GitHubRelease) -> Bool {
        VersionOrdering.compare(currentVersion, release.version) < 0
    }

    func configure(server: ServerProcess) {
        self.server = server
    }

    /// On launch: drop partial downloads, then attach ready-to-install if a complete DMG is cached.
    func prepareCacheOnLaunch() async {
        UpdateLogger.log("prepareCacheOnLaunch (app v\(currentVersion))")
        prunePartialDownloadsOnly()
        await reconcileDownloadWithDisk()
    }

    /// Promote a verified cached DMG to ready-to-install regardless of download UI state.
    /// Pass `known` when the latest release was just fetched, to save a request.
    func reconcileDownloadWithDisk(known: GitHubRelease? = nil) async {
        if case .readyToInstall = state { return }
        if case .installing = state { return }
        // No checksum published yet, so there is nothing a cached DMG could be
        // verified against (and no reason to spend an API request finding out).
        if case .pending = state { return }

        let release: GitHubRelease?
        if let known {
            release = known
        } else if let activeDownloadRelease {
            release = activeDownloadRelease
        } else if case .available(let available) = state {
            release = available
        } else {
            release = await latestRelease(userAgent)
        }
        guard let release, isNewer(release) else {
            return
        }
        let destination = cachedDMGURL(for: release)
        if await adoptCachedDMGIfValid(destination: destination, release: release, notify: false) {
            UpdateLogger.log("reconciled cache → readyToInstall v\(release.version)")
        }
    }

    private func prunePartialDownloadsOnly() {
        let items = (try? FileManager.default.contentsOfDirectory(
            at: cacheDirectory,
            includingPropertiesForKeys: nil
        )) ?? []
        for item in items where item.pathExtension == "download" {
            try? FileManager.default.removeItem(at: item)
        }
    }

    private func cachedDMGURL(for release: GitHubRelease) -> URL {
        cacheDirectory.appendingPathComponent(
            "\(preferredAssetName.replacingOccurrences(of: ".dmg", with: ""))-\(release.version).dmg"
        )
    }

    private func fileSize(at url: URL) -> Int? {
        guard FileManager.default.fileExists(atPath: url.path),
              let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
              let size = attrs[.size] as? Int else {
            return nil
        }
        return size
    }

    private func adoptCachedDMGIfValid(
        destination: URL,
        release: GitHubRelease,
        notify: Bool
    ) async -> Bool {
        guard let size = fileSize(at: destination),
              release.assetSize <= 0 || size == release.assetSize else {
            return false
        }
        // Nothing is adopted for install without a checksum match.
        guard let shaURL = release.sha256URL else {
            UpdateLogger.log("cached DMG ignored: v\(release.version) publishes no SHA256 sidecar")
            return false
        }
        do {
            let expected = try await fetchExpectedSHA256(from: shaURL)
            let verified = await Task.detached(priority: .utility) {
                Self.verifySHA256(file: destination, expectedHex: expected)
            }.value
            if !verified {
                UpdateLogger.log("cached DMG failed SHA256 check for v\(release.version)")
                try? FileManager.default.removeItem(at: destination)
                return false
            }
        } catch {
            UpdateLogger.log("cached DMG SHA256 fetch failed: \(error.localizedDescription)")
            return false
        }
        cancelActiveDownload()
        setState(.readyToInstall(localDMG: destination, release: release))
        if notify {
            UpdateNotifier.notifyDownloadReady(version: release.version)
        }
        return true
    }

    private func cancelActiveDownload() {
        downloadTask?.cancel()
        downloadTask = nil
        activeDownloader?.cancel()
        activeDownloader = nil
        activeDownloadRelease = nil
    }

    nonisolated private static func verifySHA256(file: URL, expectedHex: String) -> Bool {
        guard let handle = try? FileHandle(forReadingFrom: file) else { return false }
        defer { try? handle.close() }
        var hasher = SHA256()
        while true {
            let chunk = handle.readData(ofLength: 1_048_576)
            if chunk.isEmpty { break }
            hasher.update(data: chunk)
        }
        let digest = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        return digest == expectedHex.lowercased()
    }

    func startPolling() {
        schedulePolling(firstCheckAfter: 0)
    }

    private func schedulePolling(firstCheckAfter initialDelay: TimeInterval) {
        pollTask?.cancel()
        let sleep = pollSleep
        pollTask = Task { [weak self] in
            var delay = initialDelay
            while !Task.isCancelled {
                if delay > 0 {
                    do { try await sleep(delay) } catch { return }
                }
                await self?.checkOnce(force: false)
                guard let next = self?.nextPollDelay() else { return }
                delay = next
            }
        }
    }

    /// Hourly, except while a release's download is still being prepared.
    /// Bounded by age so a release that never gets a DMG does not keep every
    /// Mac polling GitHub's shared per-IP budget for ever.
    func nextPollDelay(now: Date = Date()) -> TimeInterval {
        if case .pending(let release) = state, release.isStillBeingPrepared(now: now) {
            return Self.pendingPollIntervalSeconds
        }
        return Self.pollIntervalSeconds
    }

    func stopPolling() {
        pollTask?.cancel()
        pollTask = nil
    }

    func restartPollingIfNeeded() {
        if automaticChecksEnabled() {
            startPolling()
        } else {
            stopPolling()
        }
    }

    func checkOnce(force: Bool = true) async {
        if !force && !automaticChecksEnabled() {
            return
        }
        if case .installing = state {
            return
        }

        await reconcileDownloadWithDisk()
        if case .readyToInstall(_, let release) = state {
            if force {
                presentUpdateAlreadyCachedAlert(version: release.version)
            }
            return
        }
        // A background poll must not repaint a running download as "checking".
        if !force, case .downloading = state {
            return
        }

        let previous = state
        setState(.checking)
        guard let release = await latestRelease(userAgent) else {
            if force {
                setState(.failed("Unable to check for updates"))
                presentCheckFailedAlert("Could not reach GitHub to check for updates. Check your network and try again.")
            } else if case .checking = state {
                // One failed poll is not news: keep what was known, so a
                // pending release also keeps its faster re-check.
                switch previous {
                case .pending, .available:
                    setState(previous)
                default:
                    setState(.idle)
                }
            }
            return
        }
        if !isNewer(release) {
            setState(.idle)
            if force {
                presentUpToDateAlert()
            }
            return
        }
        guard release.isInstallable else {
            setState(.pending(release))
            if force {
                // The running poll may be most of an hour from its next check.
                if pollTask != nil {
                    schedulePolling(firstCheckAfter: nextPollDelay())
                }
                presentDownloadPendingAlert(release: release)
            }
            return
        }
        await reconcileDownloadWithDisk(known: release)
        if case .readyToInstall(_, let cached) = state {
            if force {
                presentUpdateAlreadyCachedAlert(version: cached.version)
            }
            return
        }
        setState(.available(release))
        if force {
            presentUpdateAvailableAlert(release: release)
        }
    }

    func downloadUpdate(release: GitHubRelease) {
        cancelActiveDownload()
        downloadTask = Task { await performDownload(release: release) }
    }

    private func performDownload(release: GitHubRelease) async {
        guard !Task.isCancelled else { return }
        // No sidecar means no way to verify the DMG, so it is never installed
        // in-app: hand the user the release page instead.
        guard release.isInstallable else {
            UpdateLogger.log("v\(release.version) has no DMG with a SHA256 sidecar — opening release page instead")
            openReleaseNotes(for: release)
            return
        }
        let destination = cachedDMGURL(for: release)
        if await adoptCachedDMGIfValid(destination: destination, release: release, notify: true) {
            UpdateLogger.log("download skipped — valid cache for v\(release.version)")
            presentDownloadReadyAlert(version: release.version)
            return
        }

        UpdateLogger.log("download started v\(release.version) from \(release.downloadURL.absoluteString)")
        activeDownloadRelease = release
        setState(.downloading(progress: 0))
        do {
            try FileManager.default.createDirectory(at: cacheDirectory, withIntermediateDirectories: true)
            try? FileManager.default.removeItem(at: destination)
            let downloader = UpdateDownloader { fraction in
                Task { @MainActor in
                    UpdateController.shared.applyDownloadProgress(fraction)
                }
            }
            activeDownloader = downloader
            let timeoutSeconds = Self.downloadTimeoutSeconds
            let (tmp, response) = try await withThrowingTaskGroup(of: (URL, URLResponse).self) { group in
                group.addTask {
                    try await downloader.download(from: release.downloadURL)
                }
                group.addTask {
                    try await Task.sleep(nanoseconds: timeoutSeconds * 1_000_000_000)
                    throw UpdateError.downloadFailed("Download timed out after \(timeoutSeconds / 60) minutes")
                }
                guard let result = try await group.next() else {
                    throw UpdateError.downloadFailed("Download ended without a result")
                }
                group.cancelAll()
                return result
            }
            // Registered before the cancellation check so a download that
            // finished just as it was cancelled does not leave a staged DMG.
            // A no-op once the file has been moved into the cache.
            defer { try? FileManager.default.removeItem(at: tmp) }
            guard !Task.isCancelled else { return }
            activeDownloader = nil
            if let http = response as? HTTPURLResponse, http.statusCode != 200 {
                throw UpdateError.downloadFailed("HTTP \(http.statusCode)")
            }
            if release.assetSize > 0 {
                let size = fileSize(at: tmp) ?? 0
                if size != release.assetSize {
                    throw UpdateError.downloadFailed("Size mismatch (expected \(release.assetSize), got \(size))")
                }
            }
            // Verify the staged file *before* it enters the cache: the cache is
            // what install reads, so an unverified DMG never lands there.
            guard let shaURL = release.sha256URL else {
                throw UpdateError.verificationFailed("No SHA256 checksum published")
            }
            let expected = try await fetchExpectedSHA256(from: shaURL)
            let verified = await Task.detached(priority: .utility) {
                Self.verifySHA256(file: tmp, expectedHex: expected)
            }.value
            if !verified {
                throw UpdateError.verificationFailed("SHA256 mismatch — download discarded")
            }
            try FileManager.default.moveItem(at: tmp, to: destination)
            activeDownloadRelease = nil
            UpdateLogger.log("download complete v\(release.version) at \(destination.path)")
            setState(.readyToInstall(localDMG: destination, release: release))
            UpdateNotifier.notifyDownloadReady(version: release.version)
            presentDownloadReadyAlert(version: release.version)
        } catch is CancellationError {
            UpdateLogger.log("download cancelled v\(release.version)")
        } catch let error as UpdateError {
            activeDownloadRelease = nil
            activeDownloader = nil
            UpdateLogger.log("download failed: \(error.localizedDescription)")
            if await adoptCachedDMGIfValid(destination: destination, release: release, notify: false) {
                UpdateLogger.log("recovered to readyToInstall after download error")
                presentDownloadReadyAlert(version: release.version)
            } else {
                setState(.failed(error.localizedDescription))
            }
        } catch {
            activeDownloadRelease = nil
            activeDownloader = nil
            UpdateLogger.log("download failed: \(error.localizedDescription)")
            if await adoptCachedDMGIfValid(destination: destination, release: release, notify: false) {
                UpdateLogger.log("recovered to readyToInstall after download error")
                presentDownloadReadyAlert(version: release.version)
            } else {
                setState(.failed(error.localizedDescription))
            }
        }
    }

    private static func runAlert(title: String, text: String, style: NSAlert.Style) {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = text
        alert.alertStyle = style
        alert.addButton(withTitle: "OK")
        alert.runModal()
    }

    private func presentDownloadReadyAlert(version: String) {
        showAlert(
            "Update v\(version) ready",
            "Open the menubar popover and choose Install, or use Settings → Install and Quit.",
            .informational
        )
    }

    private func presentUpToDateAlert() {
        showAlert(
            "You're up to date",
            "\(AppBranding.displayName) v\(currentVersion) is the latest release available from GitHub.",
            .informational
        )
    }

    private func presentCheckFailedAlert(_ message: String) {
        showAlert("Update check failed", message, .warning)
    }

    private func presentDownloadPendingAlert(release: GitHubRelease) {
        if release.isStillBeingPrepared() {
            let next = pollTask == nil
                ? "Check again in a few minutes."
                : "\(AppBranding.displayName) will check again every few minutes."
            showAlert(
                "Version \(release.version) is still being prepared",
                "It has been released, but the Mac download is not ready yet. \(next)",
                .informational
            )
        } else {
            showAlert(
                "Version \(release.version) has no Mac download",
                "It has been released, but without a Mac download that can be verified and installed. Settings → Updates links to the release page.",
                .informational
            )
        }
    }

    private func presentUpdateAvailableAlert(release: GitHubRelease) {
        showAlert(
            "Update available",
            "Version \(release.version) is available. Use Download in the menubar popover or Settings → Updates.",
            .informational
        )
    }

    private func presentUpdateAlreadyCachedAlert(version: String) {
        showAlert(
            "Update v\(version) ready to install",
            "The update is already downloaded. Choose Install in the menubar popover or Settings → Install and Quit.",
            .informational
        )
    }

    func installUpdate(release: GitHubRelease, localDMG: URL) async {
        guard InstallLocation.canAutoInstall() else {
            if let url = release.downloadURL as URL? {
                NSWorkspace.shared.open(url)
            }
            return
        }
        guard let installPath = InstallLocation.applicationsInstallPath() else { return }

        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "Install update v\(release.version)?"
        alert.informativeText = "The agent will stop and \(AppBranding.displayName) will quit while the app in Applications is replaced."
        alert.addButton(withTitle: "Install and Quit")
        alert.addButton(withTitle: "Install Later")
        guard alert.runModal() == .alertFirstButtonReturn else {
            UpdateLogger.log("install deferred v\(release.version) by user")
            return
        }

        UpdateLogger.log("install started v\(release.version) dmg=\(localDMG.path)")
        setState(.installing)
        if let server {
            await server.stop()
        }

        guard let script = Bundle.main.url(
            forResource: "macos-app-install",
            withExtension: "sh",
            subdirectory: "Scripts"
        ) else {
            let message = "Installer script missing from app bundle"
            UpdateLogger.log("install failed: \(message)")
            setState(.failed(message))
            presentCheckFailedAlert(message)
            return
        }

        let logsDir = AppConfig.appSupportURL().appendingPathComponent("logs", isDirectory: true)
        try? FileManager.default.createDirectory(at: logsDir, withIntermediateDirectories: true)
        let installLogURL = logsDir.appendingPathComponent("install.log")
        if !FileManager.default.fileExists(atPath: installLogURL.path) {
            FileManager.default.createFile(atPath: installLogURL.path, contents: nil)
        }

        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/bash")
        process.arguments = [
            script.path,
            "--in-app-update",
            "--wait-for-pid", "\(ProcessInfo.processInfo.processIdentifier)",
            "--dmg", localDMG.path,
            "--install-path", installPath.path,
            "--cache-cleanup", cacheDirectory.path,
            "--log-file", installLogURL.path,
        ]
        if let logHandle = try? FileHandle(forWritingTo: installLogURL) {
            _ = try? logHandle.seekToEnd()
            let header = "\n--- install v\(release.version) \(ISO8601DateFormatter().string(from: Date())) ---\n"
            if let data = header.data(using: .utf8) {
                try? logHandle.write(contentsOf: data)
            }
            process.standardOutput = logHandle
            process.standardError = logHandle
        }
        do {
            try process.run()
        } catch {
            let message = "Failed to start installer: \(error.localizedDescription)"
            UpdateLogger.log("install failed: \(message)")
            setState(.failed(message))
            presentCheckFailedAlert(message)
            return
        }
        NSApp.terminate(nil)
    }

    func installFromReadyState() async {
        guard case .readyToInstall(let dmg, let release) = state else { return }
        await installUpdate(release: release, localDMG: dmg)
    }

    func openReleaseNotes(for release: GitHubRelease) {
        NSWorkspace.shared.open(release.releaseNotesURL)
    }

    func openDownloadInBrowser(for release: GitHubRelease) {
        NSWorkspace.shared.open(release.downloadURL)
    }

    /// The release on offer, if any. Drives the menubar badge.
    var availableRelease: GitHubRelease? {
        switch state {
        case .available(let release), .readyToInstall(_, let release):
            return release
        default:
            return nil
        }
    }

    var statusLabel: String? {
        switch state {
        case .idle:
            return nil
        case .checking:
            return "Checking for updates…"
        case .pending(let release):
            return release.isStillBeingPrepared()
                ? "v\(release.version) released — Mac download being prepared"
                : "v\(release.version) released — no Mac download"
        case .available(let release):
            return "Update available (v\(release.version))"
        case .downloading(let progress):
            if let progress {
                return String(format: "Downloading update… %.0f%%", progress * 100)
            }
            return "Downloading update…"
        case .readyToInstall(_, let release):
            return "Ready to install v\(release.version)"
        case .installing:
            return "Installing update…"
        case .failed(let message):
            return "Update failed: \(message)"
        }
    }

    func applyDownloadProgress(_ fraction: Double) {
        guard activeDownloadRelease != nil else { return }
        setState(.downloading(progress: fraction))
    }

    private func setState(_ newState: UpdateState) {
        let skipLog: Bool = {
            if case .downloading = state, case .downloading = newState { return true }
            return false
        }()
        state = newState
        if !skipLog {
            logStateTransition(newState)
        }
        NotificationCenter.default.post(name: .netllmUpdateStateDidChange, object: self)
    }

    private func logStateTransition(_ newState: UpdateState) {
        switch newState {
        case .idle:
            UpdateLogger.log("state idle")
        case .checking:
            UpdateLogger.log("state checking")
        case .pending(let release):
            UpdateLogger.log("state pending v\(release.version) (DMG or SHA256 sidecar not attached yet)")
        case .available(let release):
            UpdateLogger.log("state available v\(release.version)")
        case .downloading(let progress):
            if let progress {
                UpdateLogger.log(String(format: "state downloading %.0f%%", progress * 100))
            } else {
                UpdateLogger.log("state downloading")
            }
        case .readyToInstall(_, let release):
            UpdateLogger.log("state readyToInstall v\(release.version)")
        case .installing:
            UpdateLogger.log("state installing")
        case .failed(let message):
            UpdateLogger.log("state failed: \(message)")
        }
    }

    private func fetchExpectedSHA256(from url: URL) async throws -> String {
        var request = URLRequest(url: url)
        request.setValue(userAgent, forHTTPHeaderField: "User-Agent")
        let (data, response) = try await URLSession.shared.data(for: request)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else {
            throw UpdateError.verificationFailed("Unable to fetch checksum")
        }
        let text = String(decoding: data, as: UTF8.self)
        guard let digest = Self.parseSHA256Sidecar(text) else {
            throw UpdateError.verificationFailed("Checksum file is not a SHA256 digest")
        }
        return digest
    }

    /// First whitespace-separated field of a `<hex>  <name>` sidecar, only if it
    /// is a 64-character hex digest (tabs, CRLF and a trailing name all accepted;
    /// an HTML error page is not).
    nonisolated static func parseSHA256Sidecar(_ text: String) -> String? {
        guard let first = text.split(whereSeparator: { $0.isWhitespace }).first else { return nil }
        let digest = first.lowercased()
        guard digest.count == 64, digest.allSatisfy({ $0.isHexDigit }) else { return nil }
        return digest
    }

}

enum UpdateError: LocalizedError {
    case downloadFailed(String)
    case verificationFailed(String)

    var errorDescription: String? {
        switch self {
        case .downloadFailed(let detail), .verificationFailed(let detail):
            return detail
        }
    }
}

final class ReleasesChecker: Sendable {
    let repo: String
    let preferredAssetName: String

    init(repo: String = "matthewdcage/llm-swarm-router", preferredAssetName: String = "llm-swarm-router.dmg") {
        self.repo = repo
        self.preferredAssetName = preferredAssetName
    }

    func latestRelease(userAgent: String) async -> GitHubRelease? {
        guard let url = URL(string: "https://api.github.com/repos/\(repo)/releases/latest") else {
            return nil
        }
        var request = URLRequest(url: url)
        request.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        request.setValue(userAgent, forHTTPHeaderField: "User-Agent")
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            guard (response as? HTTPURLResponse)?.statusCode == 200 else { return nil }
            return parseRelease(data)
        } catch {
            return nil
        }
    }

    /// Decodes GitHub's `releases/latest` body; nil when unreadable or a prerelease.
    func parseRelease(_ data: Data) -> GitHubRelease? {
        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        if json["prerelease"] as? Bool == true { return nil }
        guard let tag = json["tag_name"] as? String,
              let allAssets = json["assets"] as? [[String: Any]],
              let htmlURLString = json["html_url"] as? String,
              let htmlURL = URL(string: htmlURLString) else { return nil }
        let version = tag.hasPrefix("v") ? String(tag.dropFirst()) : tag

        // GitHub lists an asset while it is still uploading; it is not there to
        // download until its state is "uploaded".
        let assets = allAssets.filter { ($0["state"] as? String ?? "uploaded") == "uploaded" }
        let publishedAt = (json["published_at"] as? String).flatMap {
            ISO8601DateFormatter().date(from: $0)
        }

        var selected: (name: String, url: URL, size: Int)?
        for asset in assets {
            guard let name = asset["name"] as? String,
                  let browser = asset["browser_download_url"] as? String,
                  let dl = URL(string: browser) else { continue }
            let size = asset["size"] as? Int ?? 0
            if name == preferredAssetName {
                selected = (name, dl, size)
                break
            }
            if selected == nil, name.hasSuffix(".dmg") {
                selected = (name, dl, size)
            }
        }
        if let picked = selected {
            let shaURL = assets.compactMap { asset -> URL? in
                guard let name = asset["name"] as? String,
                      name == "\(picked.name).sha256",
                      let browser = asset["browser_download_url"] as? String else { return nil }
                return URL(string: browser)
            }.first

            return GitHubRelease(
                version: version,
                downloadURL: picked.url,
                assetName: picked.name,
                assetSize: picked.size,
                sha256URL: shaURL,
                releaseNotesURL: htmlURL,
                hasDMGAsset: true,
                publishedAt: publishedAt
            )
        }

        return GitHubRelease(
            version: version,
            downloadURL: htmlURL,
            assetName: "",
            assetSize: 0,
            sha256URL: nil,
            releaseNotesURL: htmlURL,
            hasDMGAsset: false,
            publishedAt: publishedAt
        )
    }
}
