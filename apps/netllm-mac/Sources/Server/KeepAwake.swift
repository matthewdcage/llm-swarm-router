import Foundation
import IOKit
import IOKit.ps
import IOKit.pwr_mgt
import Observation

// Keep this Mac awake while it serves models (`agent.keep_awake`).
//
// Division of labour with the agent (netllm_core.keep_awake):
// - The agent owns the *policy*: it knows the setting and whether a local
//   engine is online, and reports `status.keep_awake.wanted`.
// - The app owns the *hold* when it launched the agent: ServerProcess sets
//   NETLLM_KEEP_AWAKE_DELEGATE=macos-app, the agent reports backend
//   "macos-app", and this controller takes the IOPMAssertions from the app
//   process. The agent then confirms them in `pmset -g assertions` by name,
//   so the status it serves is what macOS actually has.
// - An agent the app did not launch (Homebrew, `netllm serve`) holds its own
//   assertions; the app only shows its status.
//
// Nothing here needs admin rights or a consent prompt. `pmset disablesleep`
// would (it is root-only and system-wide, and keeps a closed laptop running
// in a bag), so the app never sets it; it only explains it when found.
// IOKit drops a process's assertions when it exits, so a crash cannot leave
// the Mac pinned awake; `releaseAll()` also runs on Stop Agent and on Quit.

/// `agent.keep_awake` values, in the order the UI lists them.
enum KeepAwakeMode: String, CaseIterable, Identifiable, Sendable {
    case off
    case whileServing = "while_serving"
    case always

    var id: String { rawValue }

    var label: String {
        switch self {
        case .off: "Off"
        case .whileServing: "While serving"
        case .always: "Always"
        }
    }

    var help: String {
        switch self {
        case .off:
            "This Mac may idle-sleep and drop out of the mesh."
        case .whileServing:
            "Stay awake while a local model engine (oMLX, Ollama, …) is online."
        case .always:
            "Stay awake for as long as the agent runs."
        }
    }

    init(wire: String?) {
        self = KeepAwakeMode(rawValue: wire ?? "") ?? .off
    }
}

/// `status.keep_awake`, as the agent reports it.
struct KeepAwakeStatus: Sendable, Equatable {
    var mode: KeepAwakeMode = .off
    var wanted = false
    var held = false
    var backend = ""
    var holder = ""
    var reason = ""
    var errorCode = ""
    var limits: [String] = []

    /// nil when the agent predates the field — not the same as "off".
    static func from(_ value: Any?) -> KeepAwakeStatus? {
        guard let json = value as? [String: Any] else { return nil }
        return KeepAwakeStatus(
            mode: KeepAwakeMode(wire: json["mode"] as? String),
            wanted: json["wanted"] as? Bool ?? false,
            held: json["held"] as? Bool ?? false,
            backend: json["backend"] as? String ?? "",
            holder: json["holder"] as? String ?? "",
            reason: json["reason"] as? String ?? "",
            errorCode: json["error_code"] as? String ?? "",
            limits: json["limits"] as? [String] ?? []
        )
    }

    /// The agent delegated the hold to this app.
    var delegatedToApp: Bool { backend == KeepAwakePolicy.delegateBackend }
}

/// The one decision, kept pure for XCTest.
enum KeepAwakePolicy {
    /// The IOPMAssertion name. Contract with `netllm_core.keep_awake.base.
    /// MACOS_ASSERTION_NAME` (the agent finds our assertions by it);
    /// `tests/test_keep_awake.py` pins the two literals together.
    static let assertionName = "netllm keep-awake: serving LAN inference requests"
    /// PreventSystemSleep also covers display-off sleep; macOS honours it on
    /// AC power only. PreventUserIdleSystemSleep works on battery too.
    static let assertionTypes = ["PreventUserIdleSystemSleep", "PreventSystemSleep"]
    /// Environment variable ServerProcess sets on the agent it launches.
    static let delegateEnv = "NETLLM_KEEP_AWAKE_DELEGATE"
    static let delegateBackend = "macos-app"

    /// Hold iff the agent is running, delegated the hold to us, and wants it.
    /// No status yet (first poll pending) means no hold: the agent decides.
    static func shouldHold(agentRunning: Bool, status: KeepAwakeStatus?) -> Bool {
        guard agentRunning, let status else { return false }
        return status.delegatedToApp && status.wanted
    }
}

/// What macOS will still do while the assertion is held.
struct PowerEnvironment: Equatable, Sendable {
    /// nil = unknown (no power source info).
    var onBattery: Bool?
    var lowPowerMode = false
    /// Laptop with no external display: closing the lid sleeps the Mac.
    var lidClosesToSleep = false
    /// `pmset disablesleep 1` (root-only, set outside the app).
    var sleepDisabled = false

    static func current() -> PowerEnvironment {
        var env = PowerEnvironment()
        if let blob = IOPSCopyPowerSourcesInfo()?.takeRetainedValue(),
           let source = IOPSGetProvidingPowerSourceType(blob)?.takeUnretainedValue() {
            env.onBattery = (source as String) == "Battery Power"
        }
        env.lowPowerMode = ProcessInfo.processInfo.isLowPowerModeEnabled
        let root = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOPMrootDomain"))
        if root != 0 {
            defer { IOObjectRelease(root) }
            env.lidClosesToSleep = boolProperty(root, "AppleClamshellCausesSleep")
            env.sleepDisabled = boolProperty(root, "SleepDisabled")
        }
        return env
    }

    private static func boolProperty(_ entry: io_registry_entry_t, _ key: String) -> Bool {
        guard let value = IORegistryEntryCreateCFProperty(
            entry, key as CFString, kCFAllocatorDefault, 0
        )?.takeRetainedValue() else { return false }
        return (value as? Bool) ?? false
    }
}

/// Turns a PowerEnvironment into the sentences the UI shows. Pure.
enum KeepAwakeAdvisor {
    static func notes(for env: PowerEnvironment) -> [String] {
        var notes: [String] = []
        if env.lidClosesToSleep {
            notes.append(
                "Closing the lid will sleep this Mac. macOS lets no app prevent that "
                    + "unless an external display and power are connected (clamshell mode)."
            )
        }
        if env.onBattery == true {
            notes.append(
                "On battery: only idle sleep is prevented, and the Mac still sleeps at low battery."
            )
        }
        if env.lowPowerMode {
            notes.append("Low Power Mode is on: the Mac stays awake but serves more slowly.")
        }
        if env.sleepDisabled {
            notes.append(
                "pmset disablesleep is on: this Mac never sleeps, even with the lid closed "
                    + "(set outside the app with sudo pmset)."
            )
        }
        return notes
    }
}

/// IOKit seam, so XCTest can count create/release calls.
protocol PowerAssertionAPI {
    func create(type: String, name: String) -> IOPMAssertionID?
    func release(_ id: IOPMAssertionID)
}

struct IOKitPowerAssertionAPI: PowerAssertionAPI {
    func create(type: String, name: String) -> IOPMAssertionID? {
        var id: IOPMAssertionID = 0
        let rc = IOPMAssertionCreateWithName(
            type as CFString,
            IOPMAssertionLevel(kIOPMAssertionLevelOn),
            name as CFString,
            &id
        )
        return rc == kIOReturnSuccess ? id : nil
    }

    func release(_ id: IOPMAssertionID) {
        IOPMAssertionRelease(id)
    }
}

/// Holds (or not) the app's assertions and publishes what the UI shows.
@MainActor
@Observable
final class KeepAwakeController {
    private let api: PowerAssertionAPI
    private let probe: () -> PowerEnvironment
    private var ids: [IOPMAssertionID] = []

    private(set) var status: KeepAwakeStatus?
    private(set) var environment = PowerEnvironment()
    private(set) var lastError: String?

    init(
        api: PowerAssertionAPI = IOKitPowerAssertionAPI(),
        probe: @escaping () -> PowerEnvironment = PowerEnvironment.current
    ) {
        self.api = api
        self.probe = probe
    }

    var isHoldingAssertion: Bool { !ids.isEmpty }

    /// Configured mode as the running agent reports it.
    var mode: KeepAwakeMode { status?.mode ?? .off }

    /// Held by anyone: this app, or an agent holding its own assertion.
    var isAwake: Bool { isHoldingAssertion || (status?.held ?? false) }

    var notes: [String] { mode == .off ? [] : KeepAwakeAdvisor.notes(for: environment) }

    /// One line for the popover header and the AppKit menu.
    var summary: String? {
        guard let status, status.mode != .off else { return nil }
        if isAwake { return "Keeping this Mac awake" }
        if let lastError { return "Keep awake failed: \(lastError)" }
        if status.wanted { return "Keep awake: starting…" }
        return "Keep awake: idle (no local model engine online)"
    }

    /// Called on every status poll and on agent state changes.
    func reconcile(agentRunning: Bool, status: KeepAwakeStatus?) {
        self.status = agentRunning ? status : nil
        environment = probe()
        if KeepAwakePolicy.shouldHold(agentRunning: agentRunning, status: status) {
            acquire()
        } else {
            releaseAll()
        }
    }

    private func acquire() {
        guard ids.isEmpty else { return }
        var taken: [IOPMAssertionID] = []
        for type in KeepAwakePolicy.assertionTypes {
            guard let id = api.create(type: type, name: KeepAwakePolicy.assertionName) else {
                for id in taken { api.release(id) }
                lastError = "IOPMAssertionCreateWithName(\(type)) failed"
                AppLogger.log("keep-awake: \(lastError ?? "")")
                return
            }
            taken.append(id)
        }
        ids = taken
        lastError = nil
        AppLogger.log("keep-awake: holding \(KeepAwakePolicy.assertionTypes.joined(separator: ", "))")
    }

    /// Release on Stop Agent, Quit, or when no longer wanted. Idempotent.
    func releaseAll() {
        guard !ids.isEmpty else { return }
        for id in ids { api.release(id) }
        ids = []
        AppLogger.log("keep-awake: released")
    }
}
