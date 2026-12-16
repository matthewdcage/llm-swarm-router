import XCTest

@testable import NetllmMac

/// A GitHub release is public 6 to 25 minutes before `release.yml` attaches
/// the DMG and its checksum. An app that polled in that gap used to show
/// "download manually", hide "Check for Updates…", and stay that way until the
/// next hourly poll (v0.5.3.2 and v0.5.3.3 both did this).
@MainActor
final class UpdatePendingReleaseTests: XCTestCase {
    private var originalLogURL: URL!

    override func setUp() async throws {
        originalLogURL = UpdateLogger.logURL
        UpdateLogger.logURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("update-\(UUID().uuidString).log")
    }

    override func tearDown() async throws {
        try? FileManager.default.removeItem(at: UpdateLogger.logURL)
        UpdateLogger.logURL = originalLogURL
    }

    // MARK: - Fixtures

    private struct Asset {
        let name: String
        var state = "uploaded"
    }

    private let dmg = Asset(name: "llm-swarm-router.dmg")
    private let sidecar = Asset(name: "llm-swarm-router.dmg.sha256")
    private let otherPlatforms = [
        Asset(name: "netllm_999.0.0.0_amd64.deb"), Asset(name: "netllm_999.0.0.0_amd64.deb.sha256"),
    ]

    /// Parsed from GitHub's JSON so the asset rules are under test too. The
    /// version is newer than any bundle version the test host reports.
    private func release(
        _ assets: [Asset],
        publishedMinutesAgo: Double = 2,
        version: String = "999.0.0.0"
    ) throws -> GitHubRelease {
        let base = "https://github.com/matthewdcage/llm-swarm-router/releases"
        let published = Date().addingTimeInterval(-publishedMinutesAgo * 60)
        let body: [String: Any] = [
            "tag_name": "v\(version)",
            "prerelease": false,
            "html_url": "\(base)/tag/v\(version)",
            "published_at": ISO8601DateFormatter().string(from: published),
            "assets": (otherPlatforms + assets).map {
                [
                    "name": $0.name, "state": $0.state, "size": 10,
                    "browser_download_url": "\(base)/download/v\(version)/\($0.name)",
                ]
            },
        ]
        return try XCTUnwrap(
            ReleasesChecker().parseRelease(JSONSerialization.data(withJSONObject: body)))
    }

    /// Answers each check with the next release, then repeats the last one.
    private final class Feed {
        var releases: [GitHubRelease?]
        init(_ releases: [GitHubRelease?]) { self.releases = releases }
        func next() -> GitHubRelease? {
            releases.count > 1 ? releases.removeFirst() : releases[0]
        }
    }

    private final class Alerts {
        var shown: [(title: String, text: String)] = []
    }

    private func controller(
        _ feed: Feed,
        alerts: Alerts = Alerts(),
        sleep: @escaping (TimeInterval) async throws -> Void = { _ in throw CancellationError() }
    ) -> UpdateController {
        UpdateController(
            latestRelease: { _ in feed.next() },
            automaticChecksEnabled: { true },
            pollSleep: sleep,
            showAlert: { title, text, _ in alerts.shown.append((title, text)) }
        )
    }

    // MARK: - What counts as an available update

    func testReleaseWithoutAnInstallableDownloadIsNotOffered() async throws {
        var uploading = dmg
        uploading.state = "open"
        let gaps: [(String, [Asset])] = [
            ("no DMG yet", []),
            ("DMG but no checksum", [dmg]),
            ("checksum but no DMG", [sidecar]),
            ("DMG still uploading", [uploading, sidecar]),
        ]
        for (gap, assets) in gaps {
            let pending = try release(assets)
            let alerts = Alerts()
            let controller = controller(Feed([pending]), alerts: alerts)

            await controller.checkOnce(force: false)

            XCTAssertNil(controller.availableRelease, "\(gap): must not light the badge")
            XCTAssertEqual(controller.state, .pending(pending), gap)
            XCTAssertTrue(alerts.shown.isEmpty, gap)
        }
    }

    func testReleaseWithDMGAndChecksumIsOffered() async throws {
        let ready = try release([dmg, sidecar])
        let controller = controller(Feed([ready]))
        await controller.checkOnce(force: false)
        XCTAssertEqual(controller.state, .available(ready))
        XCTAssertEqual(controller.availableRelease, ready)
    }

    // MARK: - Re-checking

    func testPendingReleaseIsRecheckedSoonAndThenOffered() async throws {
        let ready = try release([dmg, sidecar])
        let finished = expectation(description: "polling reached the third sleep")
        var delays: [TimeInterval] = []
        let controller = controller(
            // idle → reconcile and check both ask; pending asks once per poll.
            Feed([try release([]), try release([]), try release([dmg]), ready]),
            sleep: { delay in
                delays.append(delay)
                if delays.count == 3 {
                    finished.fulfill()
                    throw CancellationError()
                }
            }
        )

        controller.startPolling()
        await fulfillment(of: [finished], timeout: 5)

        XCTAssertEqual(delays, [600, 600, 3600])
        XCTAssertEqual(controller.state, .available(ready))
    }

    func testAFailedPollKeepsThePendingRelease() async throws {
        let pending = try release([])
        let controller = controller(Feed([pending, pending, nil]))
        await controller.checkOnce(force: false)
        await controller.checkOnce(force: false)
        XCTAssertEqual(controller.state, .pending(pending))
        XCTAssertEqual(controller.nextPollDelay(), 600)
    }

    func testManualCheckBringsTheNextPollForward() async throws {
        let current = try release([dmg, sidecar], version: "0.0.1")
        let feed = Feed([current])
        let idle = expectation(description: "hourly sleep")
        let soon = expectation(description: "short sleep")
        let controller = controller(
            feed,
            sleep: { delay in
                (delay == 3600 ? idle : soon).fulfill()
                try await Task.sleep(for: .seconds(60))
            }
        )
        controller.startPolling()
        await fulfillment(of: [idle], timeout: 5)

        feed.releases = [try release([])]
        await controller.checkOnce(force: true)

        await fulfillment(of: [soon], timeout: 5)
        controller.stopPolling()
    }

    // MARK: - Telling the user

    func testManualCheckSaysTheDownloadIsStillBeingPrepared() async throws {
        let alerts = Alerts()
        let controller = controller(Feed([try release([])]), alerts: alerts)
        await controller.checkOnce(force: true)
        XCTAssertEqual(
            alerts.shown.map(\.title), ["Version 999.0.0.0 is still being prepared"])
        XCTAssertEqual(
            controller.statusLabel, "v999.0.0.0 released — Mac download being prepared")
    }

    /// A lost build must not be "being prepared" for ever, nor polled at the
    /// short interval for ever. The release page stays the manual route.
    func testReleaseThatNeverGetsADMGSaysSo() async throws {
        let alerts = Alerts()
        let abandoned = try release([], publishedMinutesAgo: 7 * 60)
        let controller = controller(Feed([abandoned]), alerts: alerts)
        await controller.checkOnce(force: true)
        XCTAssertNil(controller.availableRelease)
        XCTAssertEqual(alerts.shown.map(\.title), ["Version 999.0.0.0 has no Mac download"])
        XCTAssertTrue(alerts.shown[0].text.contains("release page"))
        XCTAssertEqual(controller.statusLabel, "v999.0.0.0 released — no Mac download")
        XCTAssertEqual(controller.nextPollDelay(), 3600)
    }
}
