import Foundation
import Vision

guard CommandLine.arguments.count == 2 else { exit(2) }

let url = URL(fileURLWithPath: CommandLine.arguments[1])
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.recognitionLanguages = ["ru-RU", "en-US"]
request.usesLanguageCorrection = true

do {
    try VNImageRequestHandler(url: url).perform([request])
    let lines: [[String: Any]] = (request.results ?? []).compactMap { observation in
        guard let text = observation.topCandidates(1).first?.string else { return nil }
        let box = observation.boundingBox
        return ["text": text, "x": box.minX, "y": box.midY, "height": box.height]
    }
    FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: lines))
} catch {
    exit(1)
}
