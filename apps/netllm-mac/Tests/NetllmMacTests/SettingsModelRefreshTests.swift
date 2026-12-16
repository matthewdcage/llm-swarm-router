import XCTest
@testable import NetllmMac

/// Canned agent for `URLSession.shared`, so the real AgentAPI decode path and
/// `refreshLiveData()` run without a server. Unknown paths answer 404.
private final class StubAgent: URLProtocol {
    nonisolated(unsafe) static var bodies: [String: String] = [:]

    override class func canInit(with request: URLRequest) -> Bool {
        request.url?.host == "127.0.0.1"
    }

    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let url = request.url!
        let body = Self.bodies[url.path]
        let response = HTTPURLResponse(
            url: url, statusCode: body == nil ? 404 : 200, httpVersion: nil, headerFields: nil
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data((body ?? "{}").utf8))
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}

    /// One local oMLX and one LAN peer, shaped like GET /netllm/v1/status
    /// (model ids live under `health.models`).
    static func serve(local: [String], peer: [String]) {
        func list(_ ids: [String]) -> String {
            "[" + ids.map { "\"\($0)\"" }.joined(separator: ",") + "]"
        }
        bodies = [
            "/health": #"{"status":"ok"}"#,
            "/netllm/v1/status": """
            {"agent_id":"aaaa1111","hostname":"this-mac","backends":[
              {"id":"local-1","provider":"omlx","base_url":"http://127.0.0.1:8080/v1",
               "local":true,"agent_id":"aaaa1111",
               "health":{"status":"online","models":\(list(local))}},
              {"id":"peer:bbbb2222","provider":"custom","base_url":"http://10.0.0.9:11400/v1",
               "local":false,"agent_id":"bbbb2222",
               "health":{"status":"online","models":\(list(peer))}}
            ],"peers":[{"agent_id":"bbbb2222","hostname":"other-mac"}]}
            """,
            "/v1/models": "{\"data\":["
                + Set(local + peer).sorted().map { "{\"id\":\"\($0)\"}" }.joined(separator: ",")
                + "]}",
        ]
    }
}

@MainActor
final class SettingsModelRefreshTests: XCTestCase {
    private let qwen4 = "Qwen4-35B-A3B-oQ4e-mtp"

    override func setUp() async throws {
        URLProtocol.registerClass(StubAgent.self)
    }

    override func tearDown() async throws {
        URLProtocol.unregisterClass(StubAgent.self)
        StubAgent.bodies = [:]
    }

    private func makeModel() -> SettingsViewModel {
        // Building the CLI environment reads stored cloud keys from the login
        // Keychain unless the variable is already set; on a developer's Mac
        // that would put a permission dialog on screen mid-test.
        for pair in KeychainStore.CloudKeyEnv.injectionPairs(remembered: [:]) {
            setenv(pair.envVar, "test", 0)
        }
        return SettingsViewModel(
            runtime: PythonRuntime(),
            configPath: URL(fileURLWithPath: "/nonexistent/netllm-test.toml")
        )
    }

    func testPollPicksUpAddedAndRemovedModels() async {
        let model = makeModel()
        StubAgent.serve(local: ["gemma-a"], peer: ["bge-b"])
        await model.refreshLiveData()
        XCTAssertEqual(model.knownModelIDs.map(\.value), ["bge-b", "gemma-a"])

        StubAgent.serve(local: ["gemma-a", qwen4], peer: ["bge-b"])
        await model.refreshLiveData()
        XCTAssertEqual(model.knownModelIDs.map(\.value), ["bge-b", "gemma-a", qwen4])
        XCTAssertEqual(model.status?.backends.first?.models, ["gemma-a", qwen4])

        StubAgent.serve(local: ["gemma-a"], peer: ["bge-b"])
        await model.refreshLiveData()
        XCTAssertFalse(model.knownModelIDs.contains { $0.value == qwen4 })
    }

    func testPollKeepsDraftSearchAndCollapsedGroups() async {
        let model = makeModel()
        StubAgent.serve(local: ["gemma-a"], peer: [])
        await model.refreshLiveData()
        let pool = model.addModelPool()
        model.addModel("gemma-a", toPool: pool)
        model.modelsSearchText = "qwen 4"
        model.modelsCollapsedGroups = ["peer-bbbb2222"]

        StubAgent.serve(local: ["gemma-a", qwen4], peer: [])
        await model.refreshLiveData()
        XCTAssertEqual(model.pools(containing: "gemma-a").map(\.name), [pool])
        XCTAssertEqual(model.modelsSearchText, "qwen 4")
        XCTAssertEqual(model.modelsCollapsedGroups, ["peer-bbbb2222"])
    }

    /// The Backends page only showed "18 models", so no model could be found
    /// there by name.
    func testBackendRowNamesEveryServedModel() async {
        let model = makeModel()
        StubAgent.serve(local: ["gemma-a", qwen4, "bge-b"], peer: [])
        await model.refreshLiveData()
        XCTAssertEqual(
            model.status?.backends.first?.modelNamesLine, "bge-b · gemma-a · \(qwen4)"
        )
    }

    /// Toolbar Refresh used to assign the file on disk over the draft.
    func testReloadKeepsUnsavedPoolEditAndTakesDiskChanges() throws {
        let model = makeModel()
        var disk = NetllmConfigDocument()
        disk.routing.model_pools["chat"] = .object(["models": .strings(["gemma-a"])])
        disk.routing.health_ttl_s = 30
        try model.adoptLoadedDocument(disk)
        XCTAssertFalse(model.hasUnsavedEdits)

        model.addModel(qwen4, toPool: "chat")
        XCTAssertTrue(model.hasUnsavedEdits)

        disk.routing.health_ttl_s = 15
        disk.discovery["provider_urls"] = .object(["omlx": .strings(["http://127.0.0.1:8088/v1"])])
        try model.adoptLoadedDocument(disk)
        XCTAssertEqual(model.pools(containing: qwen4).map(\.name), ["chat"])
        XCTAssertEqual(model.document.routing.health_ttl_s, 15)
        XCTAssertEqual(
            model.document.discovery["provider_urls"], disk.discovery["provider_urls"]
        )
        XCTAssertTrue(model.hasUnsavedEdits)
    }

    /// Save writes the whole draft, so a menu bar toggle made after the window
    /// loaded must reach the draft first.
    func testKeepAwakeSetElsewhereSurvivesAnUnrelatedEdit() throws {
        let model = makeModel()
        try model.adoptLoadedDocument(NetllmConfigDocument())
        model.addModel(qwen4, toPool: model.addModelPool())

        var disk = NetllmConfigDocument()
        disk.agent.keep_awake = "while_serving"
        model.adoptKeepAwake(from: disk)
        XCTAssertEqual(model.document.agent.keep_awake, "while_serving")
        XCTAssertFalse(model.pools(containing: qwen4).isEmpty)
    }

    func testKeepAwakeChosenInSettingsWinsOverTheFile() throws {
        let model = makeModel()
        try model.adoptLoadedDocument(NetllmConfigDocument())
        model.document.agent.keep_awake = "always"

        var disk = NetllmConfigDocument()
        disk.agent.keep_awake = "while_serving"
        model.adoptKeepAwake(from: disk)
        XCTAssertEqual(model.document.agent.keep_awake, "always")
        XCTAssertTrue(model.hasUnsavedEdits)
    }

    func testReloadKeepsUnsavedClusterTokenToggle() throws {
        let model = makeModel()
        try model.adoptLoadedDocument(NetllmConfigDocument())
        model.requireClusterToken = true
        try model.adoptLoadedDocument(NetllmConfigDocument())
        XCTAssertTrue(model.requireClusterToken)
    }
}

final class ConfigDraftMergeTests: XCTestCase {
    private func pools(_ names: String...) -> NetllmConfigDocument {
        var doc = NetllmConfigDocument()
        for name in names { doc.routing.model_pools[name] = .object(["enabled": .bool(true)]) }
        return doc
    }

    func testUntouchedDraftTakesDisk() throws {
        let merged = try ConfigDraftMerge.merge(
            base: pools("a"), draft: pools("a"), disk: pools("b")
        )
        XCTAssertFalse(ConfigDraftMerge.differs(merged, pools("b")))
    }

    func testAddedAndRemovedPoolsSurviveAReload() throws {
        // Draft removed "a" and added "c"; disk gained "d".
        let merged = try ConfigDraftMerge.merge(
            base: pools("a", "b"), draft: pools("b", "c"), disk: pools("a", "b", "d")
        )
        XCTAssertEqual(merged.routing.model_pools.keys.sorted(), ["b", "c", "d"])
    }

    func testSameListEditedOnBothSidesKeepsTheDraft() throws {
        func doc(_ peers: [String]) -> NetllmConfigDocument {
            var doc = NetllmConfigDocument()
            doc.swarm["peers"] = .strings(peers)
            return doc
        }
        let merged = try ConfigDraftMerge.merge(
            base: doc([]), draft: doc(["mine"]), disk: doc(["theirs"])
        )
        XCTAssertEqual(merged.swarm.stringArray("peers"), ["mine"])
    }
}

final class NameSearchTests: XCTestCase {
    private let ids = [
        "bge-m3:latest", "gemma-4-26B-A4B-it-DFlash", "Qwen3.8-27B-nvfp4",
        "Qwen4-35B-A3B-oQ4e-mtp",
    ].map { SchemaSuggestion($0) }

    func testFindsQwen4HoweverItIsTyped() {
        for query in ["qwen4", "qwen 4", "Qwen-4", "qwen4 35b", "35b qwen", " QWEN4 "] {
            XCTAssertTrue(
                NameSearch.filter(ids, query: query).contains {
                    $0.value == "Qwen4-35B-A3B-oQ4e-mtp"
                },
                query
            )
        }
    }

    func testWholeRunRanksAheadOfScatteredWords() {
        XCTAssertEqual(
            NameSearch.filter(ids, query: "qwen 4").map(\.value),
            ["Qwen4-35B-A3B-oQ4e-mtp", "Qwen3.8-27B-nvfp4"]
        )
    }

    func testEmptyQueryKeepsEverythingAndNonsenseMatchesNothing() {
        XCTAssertEqual(NameSearch.filter(ids, query: "  ").count, ids.count)
        XCTAssertTrue(NameSearch.filter(ids, query: "llama").isEmpty)
    }

    func testMatchesLabelAsWellAsValue() {
        let host = SchemaSuggestion("098fceb0", label: "studio-mini.local (098fceb0)")
        XCTAssertEqual(NameSearch.filter([host], query: "studio mini"), [host])
    }
}
