import Foundation

/// Aggregate counts only. A missed check must never mean "all clear".
struct CaptureAlertSummary: Decodable, Equatable {
    let asOfMs: Int64
    let paused: Bool
    let blocked: Int
    let review: Int
    let setup: Int

    enum CodingKeys: String, CodingKey {
        case asOfMs = "as_of_ms"
        case paused, blocked, review, setup
    }

    func isFresh(at now: Date) -> Bool {
        let age = now.timeIntervalSince1970 - Double(asOfMs) / 1000
        return (-2..<210).contains(age)
            && (0...4096).contains(blocked) && (0...4096).contains(review)
            && (0...1).contains(setup)
            && (!paused || (blocked == 0 && review == 0 && setup == 0))
    }

    var attention: Int { blocked + review }

    var label: String {
        var parts: [String] = []
        if blocked > 0 { parts.append("\(blocked) 项受阻") }
        if review > 0 { parts.append("\(review) 项待核对") }
        if setup > 0 { parts.append("网页 AI 可配对") }
        return parts.joined(separator: " · ")
    }
}
