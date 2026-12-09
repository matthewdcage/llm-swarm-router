import XCTest

@testable import NetllmMac

/// `UpdateController.parseSHA256Sidecar` decides what the downloaded DMG is
/// compared against. Anything that is not a 64-hex digest must be refused —
/// an HTML error page returned with 200 used to become the "expected" hash.
final class UpdateSidecarTests: XCTestCase {
    private let digest = String(repeating: "ab", count: 32)

    func testReleaseSidecarFormat() {
        // write-sha256-sidecar.sh: "<hex>  <name>\n"
        XCTAssertEqual(
            UpdateController.parseSHA256Sidecar("\(digest)  llm-swarm-router.dmg\n"),
            digest)
    }

    func testBareDigestTabsAndCRLF() {
        XCTAssertEqual(UpdateController.parseSHA256Sidecar(digest), digest)
        XCTAssertEqual(
            UpdateController.parseSHA256Sidecar("\(digest)\tllm-swarm-router.dmg\r\n"), digest)
        XCTAssertEqual(
            UpdateController.parseSHA256Sidecar(digest.uppercased() + "\n"), digest)
    }

    func testNonDigestsAreRefused() {
        XCTAssertNil(UpdateController.parseSHA256Sidecar(""))
        XCTAssertNil(UpdateController.parseSHA256Sidecar("<!DOCTYPE html><html>"))
        XCTAssertNil(UpdateController.parseSHA256Sidecar("abc123  llm-swarm-router.dmg"))
        XCTAssertNil(UpdateController.parseSHA256Sidecar(String(repeating: "z", count: 64)))
    }

    /// The in-app update this release depends on, through the comparator the
    /// updater now uses (it used `String.compare(.numeric)` before).
    func testInstalledReleaseSeesNextAsNewer() {
        XCTAssertEqual(VersionOrdering.compare("0.5.2.0", "0.5.3.0"), -1)
        XCTAssertEqual(VersionOrdering.compare("0.5.3.0", "0.5.3.0"), 0)
        XCTAssertEqual(VersionOrdering.compare("0.5.3", "0.5.3.0"), 0)
    }
}
