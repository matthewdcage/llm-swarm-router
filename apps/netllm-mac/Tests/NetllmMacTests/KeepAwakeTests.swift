import IOKit.pwr_mgt
import XCTest
@testable import NetllmMac

/// Counts IOKit calls instead of making them.
final class FakePowerAssertionAPI: PowerAssertionAPI {
    var created: [(type: String, name: String)] = []
    var released: [IOPMAssertionID] = []
    var failType: String?
    private var next: IOPMAssertionID = 100

    func create(type: String, name: String) -> IOPMAssertionID? {
        if type == failType { return nil }
        created.append((type, name))
        next += 1
        return next
    }

    func release(_ id: IOPMAssertionID) {
        released.append(id)
    }
}

final class KeepAwakePolicyTests: XCTestCase {
    private func status(wanted: Bool, backend: String = "macos-app") -> KeepAwakeStatus {
        KeepAwakeStatus(mode: .whileServing, wanted: wanted, backend: backend)
    }

    func testHoldsOnlyWhenRunningDelegatedAndWanted() {
        XCTAssertTrue(KeepAwakePolicy.shouldHold(agentRunning: true, status: status(wanted: true)))
        XCTAssertFalse(KeepAwakePolicy.shouldHold(agentRunning: false, status: status(wanted: true)))
        XCTAssertFalse(KeepAwakePolicy.shouldHold(agentRunning: true, status: status(wanted: false)))
        XCTAssertFalse(KeepAwakePolicy.shouldHold(agentRunning: true, status: nil))
    }

    /// An agent the app did not launch holds its own assertion (backend
    /// "iokit"); the app must not take a second one.
    func testDoesNotDoubleHoldForASelfHoldingAgent() {
        XCTAssertFalse(
            KeepAwakePolicy.shouldHold(agentRunning: true, status: status(wanted: true, backend: "iokit"))
        )
    }

    /// Contract with netllm_core.keep_awake.base (tests/test_keep_awake.py
    /// pins the Python side of the same literals).
    func testWireContract() {
        XCTAssertEqual(KeepAwakePolicy.assertionName, "netllm keep-awake: serving LAN inference requests")
        XCTAssertEqual(KeepAwakePolicy.delegateEnv, "NETLLM_KEEP_AWAKE_DELEGATE")
        XCTAssertEqual(KeepAwakePolicy.delegateBackend, "macos-app")
        XCTAssertEqual(KeepAwakePolicy.assertionTypes, ["PreventUserIdleSystemSleep", "PreventSystemSleep"])
    }

    func testModeWireValues() {
        XCTAssertEqual(KeepAwakeMode.allCases.map(\.rawValue), ["off", "while_serving", "always"])
        XCTAssertEqual(KeepAwakeMode(wire: "while_serving"), .whileServing)
        XCTAssertEqual(KeepAwakeMode(wire: "bogus"), .off)
        XCTAssertEqual(KeepAwakeMode(wire: nil), .off)
    }

    func testStatusDecode() throws {
        let json: [String: Any] = [
            "mode": "always", "wanted": true, "held": false, "backend": "macos-app",
            "holder": "", "reason": "Waiting for the app", "error_code": "delegate_missing",
            "limits": ["Closing the lid will sleep this Mac"],
        ]
        let status = try XCTUnwrap(KeepAwakeStatus.from(json))
        XCTAssertEqual(status.mode, .always)
        XCTAssertTrue(status.wanted)
        XCTAssertTrue(status.delegatedToApp)
        XCTAssertEqual(status.errorCode, "delegate_missing")
        XCTAssertEqual(status.limits.count, 1)
        XCTAssertNil(KeepAwakeStatus.from(nil), "absent key is an old agent, not 'off'")
    }

    func testAdvisorExplainsWhatMacOSStillDoes() {
        let notes = KeepAwakeAdvisor.notes(
            for: PowerEnvironment(onBattery: true, lowPowerMode: true, lidClosesToSleep: true, sleepDisabled: true)
        )
        XCTAssertEqual(notes.count, 4)
        XCTAssertTrue(notes[0].contains("lid"))
        XCTAssertTrue(notes[1].contains("battery"))
        XCTAssertTrue(notes[2].contains("Low Power Mode"))
        XCTAssertTrue(notes[3].contains("disablesleep"))
        XCTAssertEqual(KeepAwakeAdvisor.notes(for: PowerEnvironment(onBattery: false)), [])
    }

    func testAgentSectionDecodesWithoutKeepAwake() throws {
        let data = Data(#"{"listen":"0.0.0.0:11400","role":"peer"}"#.utf8)
        let agent = try JSONDecoder().decode(NetllmConfigDocument.AgentSection.self, from: data)
        XCTAssertEqual(agent.keep_awake, "off")
        XCTAssertEqual(agent.listen, "0.0.0.0:11400")
        XCTAssertTrue(agent.advertise)
    }
}

final class KeepAwakeControllerTests: XCTestCase {
    private let wanted = KeepAwakeStatus(mode: .whileServing, wanted: true, backend: "macos-app")
    private let notWanted = KeepAwakeStatus(mode: .whileServing, wanted: false, backend: "macos-app")

    @MainActor
    private func controller(_ api: FakePowerAssertionAPI) -> KeepAwakeController {
        KeepAwakeController(api: api, probe: { PowerEnvironment(onBattery: true, lidClosesToSleep: true) })
    }

    @MainActor
    func testTakesBothNamedAssertionsOnceAndReleasesWhenNotWanted() {
        let api = FakePowerAssertionAPI()
        let ctl = controller(api)
        ctl.reconcile(agentRunning: true, status: wanted)
        ctl.reconcile(agentRunning: true, status: wanted)
        XCTAssertEqual(api.created.map { $0.type }, KeepAwakePolicy.assertionTypes)
        XCTAssertTrue(api.created.allSatisfy { $0.name == KeepAwakePolicy.assertionName })
        XCTAssertTrue(ctl.isHoldingAssertion)
        XCTAssertEqual(ctl.summary, "Keeping this Mac awake")
        XCTAssertEqual(ctl.notes.count, 2)

        ctl.reconcile(agentRunning: true, status: notWanted)
        XCTAssertEqual(api.released.count, 2)
        XCTAssertFalse(ctl.isHoldingAssertion)
    }

    @MainActor
    func testAgentStoppingReleases() {
        let api = FakePowerAssertionAPI()
        let ctl = controller(api)
        ctl.reconcile(agentRunning: true, status: wanted)
        ctl.reconcile(agentRunning: false, status: wanted)
        XCTAssertEqual(api.released.count, 2)
        XCTAssertNil(ctl.summary, "no status while the agent is stopped")
    }

    @MainActor
    func testReleaseAllIsIdempotent() {
        let api = FakePowerAssertionAPI()
        let ctl = controller(api)
        ctl.reconcile(agentRunning: true, status: wanted)
        ctl.releaseAll()
        ctl.releaseAll()
        XCTAssertEqual(api.released.count, 2)
    }

    @MainActor
    func testPartialFailureRollsBackAndReports() {
        let api = FakePowerAssertionAPI()
        api.failType = "PreventSystemSleep"
        let ctl = controller(api)
        ctl.reconcile(agentRunning: true, status: wanted)
        XCTAssertFalse(ctl.isHoldingAssertion)
        XCTAssertEqual(api.released.count, 1, "the first assertion is rolled back")
        XCTAssertTrue(ctl.summary?.contains("failed") ?? false)
    }

    @MainActor
    func testOffModeHasNoSummaryOrNotes() {
        let api = FakePowerAssertionAPI()
        let ctl = controller(api)
        ctl.reconcile(agentRunning: true, status: KeepAwakeStatus(mode: .off, backend: "macos-app"))
        XCTAssertNil(ctl.summary)
        XCTAssertEqual(ctl.notes, [])
        XCTAssertTrue(api.created.isEmpty)
    }

    /// Real IOKit, released immediately: proves the CFString/level plumbing.
    @MainActor
    func testRealIOKitAssertionRoundTrip() {
        let api = IOKitPowerAssertionAPI()
        guard let id = api.create(type: "PreventUserIdleSystemSleep", name: "netllm XCTest (released immediately)") else {
            return XCTFail("IOPMAssertionCreateWithName failed")
        }
        api.release(id)
    }

    // MARK: - First-run config

    private func welcomeConfig(at path: URL) throws -> String {
        var config = AppConfig.load()
        config.configPath = path
        try config.save(bindHost: "127.0.0.1", port: 11400, autoStart: true, lanMode: true)
        return try String(contentsOf: path, encoding: .utf8)
    }

    /// The agent reads a missing key as "updated from 0.5.3.x" and keeps the
    /// Mac awake, so a new install has to say "off" itself.
    func testNewConfigStatesKeepAwakeOff() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: dir) }
        let text = try welcomeConfig(at: dir.appendingPathComponent("config.toml"))
        XCTAssertTrue(text.contains("\nkeep_awake = \"off\"\n"), text)
    }

    func testExistingConfigIsNotGivenAKeepAwakeValue() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: dir) }
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let path = dir.appendingPathComponent("config.toml")
        try "[agent]\nlisten = \"127.0.0.1:11400\"\n".write(to: path, atomically: true, encoding: .utf8)
        XCTAssertFalse(try welcomeConfig(at: path).contains("keep_awake"))
    }
}
