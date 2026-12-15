import SwiftUI

/// Forgiving text match for model, provider and host names.
///
/// Model ids run words together ("Qwen4-35B-A3B-oQ4e-mtp"), so a plain
/// substring test for what people type ("qwen 4", "qwen4 35b") finds nothing.
/// Case and punctuation are ignored and every word has to appear.
enum NameSearch {
    static func matches(_ text: String, query: String) -> Bool {
        let words = query.split(whereSeparator: \.isWhitespace).map { normalize(String($0)) }
            .filter { !$0.isEmpty }
        guard !words.isEmpty else {
            let raw = query.trimmingCharacters(in: .whitespaces)
            return raw.isEmpty || text.contains(raw)
        }
        let haystack = normalize(text)
        return words.allSatisfy(haystack.contains)
    }

    /// Matching suggestions, the ones containing the query as one run first:
    /// "qwen 4" lists Qwen4 ahead of "Qwen3.8-27B-nvfp4".
    static func filter(_ suggestions: [SchemaSuggestion], query: String) -> [SchemaSuggestion] {
        let hits = suggestions.filter {
            matches($0.label, query: query) || matches($0.value, query: query)
        }
        let run = normalize(query)
        guard !run.isEmpty else { return hits }
        func hasRun(_ s: SchemaSuggestion) -> Bool {
            normalize(s.label).contains(run) || normalize(s.value).contains(run)
        }
        return hits.filter(hasRun) + hits.filter { !hasRun($0) }
    }

    private static func normalize(_ text: String) -> String {
        String(text.lowercased().unicodeScalars.filter(CharacterSet.alphanumerics.contains))
    }
}

/// Filterable list of known values, shown in a popover.
///
/// This used to be a `Menu`. With a whole mesh's models in it (47 rows,
/// 1090 pt) the menu was taller than the screen, so the names sorted last sat
/// out of sight below its scroll arrow and looked missing. A menu is also
/// frozen while open; this list picks up live changes in place, keeping the
/// filter text and scroll position.
@MainActor
struct SuggestionPicker: View {
    let suggestions: [SchemaSuggestion]
    let onPick: (String) -> Void

    @State private var query = ""
    @FocusState private var filterFocused: Bool

    private static let rowHeight: CGFloat = 26
    private static let maxListHeight: CGFloat = 320

    var body: some View {
        let matches = NameSearch.filter(suggestions, query: query)
        VStack(alignment: .leading, spacing: 8) {
            TextField("Filter", text: $query)
                .textFieldStyle(.roundedBorder)
                .focused($filterFocused)
                .onSubmit { if let first = matches.first { onPick(first.value) } }
            if matches.isEmpty {
                Text(suggestions.isEmpty ? "Nothing left to add." : "No match.")
                    .foregroundStyle(.secondary)
            } else {
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 0) {
                        ForEach(matches) { suggestion in
                            Button { onPick(suggestion.value) } label: {
                                Text(suggestion.label)
                                    .lineLimit(1)
                                    .truncationMode(.middle)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .frame(height: Self.rowHeight)
                                    .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .help(suggestion.label)
                        }
                    }
                }
                .frame(height: min(CGFloat(matches.count) * Self.rowHeight, Self.maxListHeight))
                // A new filter starts at the top. Without this a list scrolled
                // down stays at its old offset, past the end of a short
                // result, and shows nothing. Live changes keep the offset.
                .id(query)
            }
        }
        .padding(12)
        .frame(width: 420)
        .onAppear { filterFocused = true }
    }
}
