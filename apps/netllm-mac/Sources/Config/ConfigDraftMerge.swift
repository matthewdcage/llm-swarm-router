import Foundation

/// Three-way merge for the Settings draft.
///
/// Refresh, "Refresh scan", "Scan & save" and "Enable gateway" all re-read
/// config.toml (the last three because the CLI just wrote to it). Assigning
/// the result over the draft threw away every edit the user had not saved
/// yet: adding a model to a pool and then pressing Refresh lost the pool
/// edit. Merging key by key keeps the user's edits and still picks up what
/// changed on disk.
enum ConfigDraftMerge {
    /// - `base`: the document as last loaded or saved (what the draft started from)
    /// - `draft`: what the user is looking at
    /// - `disk`: what was just read
    static func merge(
        base: NetllmConfigDocument,
        draft: NetllmConfigDocument,
        disk: NetllmConfigDocument
    ) throws -> NetllmConfigDocument {
        let merged = merge(
            base: try tree(base), draft: try tree(draft), disk: try tree(disk)
        ) ?? .object([:])
        return try JSONDecoder().decode(
            NetllmConfigDocument.self, from: try JSONEncoder().encode(merged)
        )
    }

    static func differs(_ a: NetllmConfigDocument, _ b: NetllmConfigDocument) -> Bool {
        guard let lhs = try? tree(a), let rhs = try? tree(b) else { return true }
        return lhs != rhs
    }

    /// `nil` is "key absent", so adding and removing a pool or alias merge
    /// like any other edit. Lists are atomic: both sides having changed one
    /// keeps the draft's, which is what Save would have written anyway.
    private static func merge(
        base: JSONValue?, draft: JSONValue?, disk: JSONValue?
    ) -> JSONValue? {
        if draft == base { return disk }
        if disk == base { return draft }
        guard let draftKeys = draft?.objectValue, let diskKeys = disk?.objectValue else {
            return draft
        }
        let baseKeys = base?.objectValue ?? [:]
        var out: [String: JSONValue] = [:]
        for key in Set(draftKeys.keys).union(diskKeys.keys) {
            out[key] = merge(base: baseKeys[key], draft: draftKeys[key], disk: diskKeys[key])
        }
        return .object(out)
    }

    private static func tree(_ document: NetllmConfigDocument) throws -> JSONValue {
        try JSONDecoder().decode(JSONValue.self, from: try JSONEncoder().encode(document))
    }
}
