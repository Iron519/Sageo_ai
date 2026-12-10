import Vision
import AppKit
import Foundation

struct OCRBlock: Codable {
    let text: String
    let confidence: Double
    let x: Int        // pixel x (top-left)
    let y: Int        // pixel y (top-left)
    let width: Int
    let height: Int
    let yPercent: Double
    let xPercent: Double
}

struct OCROutput: Codable {
    let imageWidth: Int
    let imageHeight: Int
    let blockCount: Int
    let blocks: [OCRBlock]
}

func runOCR(imagePath: String) -> OCROutput? {
    guard let nsImage = NSImage(contentsOfFile: imagePath),
          let cgImage = nsImage.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        FileHandle.standardError.write("无法加载图片: \(imagePath)\n".data(using: .utf8)!)
        return nil
    }

    let imgW = cgImage.width
    let imgH = cgImage.height

    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    request.recognitionLanguages = ["zh-Hans", "en-US"]

    let handler = VNImageRequestHandler(cgImage: cgImage)
    do {
        try handler.perform([request])
    } catch {
        FileHandle.standardError.write("OCR 执行失败: \(error)\n".data(using: .utf8)!)
        return nil
    }

    guard let observations = request.results else {
        return OCROutput(imageWidth: imgW, imageHeight: imgH, blockCount: 0, blocks: [])
    }

    var blocks: [OCRBlock] = []
    for obs in observations {
        guard let candidate = obs.topCandidates(1).first else { continue }
        let text = candidate.string
        let confidence = obs.confidence
        let bbox = obs.boundingBox

        let px = Int(bbox.origin.x * Double(imgW))
        let py = Int((1.0 - bbox.origin.y - bbox.size.height) * Double(imgH))
        let pw = Int(bbox.size.width * Double(imgW))
        let ph = Int(bbox.size.height * Double(imgH))

        blocks.append(OCRBlock(
            text: text,
            confidence: Double(confidence),
            x: px,
            y: py,
            width: pw,
            height: ph,
            yPercent: Double(py) / Double(imgH) * 100.0,
            xPercent: Double(px) / Double(imgW) * 100.0
        ))
    }

    // 按 Y 坐标排序（从上到下）
    blocks.sort { $0.y < $1.y }

    return OCROutput(imageWidth: imgW, imageHeight: imgH, blockCount: blocks.count, blocks: blocks)
}

// --- main ---
let args = CommandLine.arguments
if args.count < 2 {
    FileHandle.standardError.write("用法: swift ocr_vision.swift <图片路径>\n".data(using: .utf8)!)
    exit(1)
}

let imagePath = args[1]
guard let output = runOCR(imagePath: imagePath) else {
    exit(1)
}

let encoder = JSONEncoder()
encoder.outputFormatting = .prettyPrinted
if let jsonData = try? encoder.encode(output),
   let jsonString = String(data: jsonData, encoding: .utf8) {
    print(jsonString)
} else {
    FileHandle.standardError.write("JSON 编码失败\n".data(using: .utf8)!)
    exit(1)
}
