import AppKit

// Match the three ascending bars in frontend/public/favicon.svg.
let folder = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
for side in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let pixels = side * scale
        let image = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels,
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
            colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
        let context = NSGraphicsContext(bitmapImageRep: image)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = context
        let ratio = CGFloat(pixels) / 1024
        let cg = context.cgContext
        cg.scaleBy(x: ratio, y: ratio)
        let rect = CGRect(x: 100, y: 100, width: 824, height: 824)
        let base = NSBezierPath(roundedRect: rect, xRadius: 187, yRadius: 187)
        cg.saveGState()
        cg.setShadow(offset: CGSize(width: 0, height: -10), blur: 21,
                     color: NSColor.black.withAlphaComponent(0.28).cgColor)
        NSColor.black.setFill()
        base.fill()
        cg.restoreGState()
        NSGradient(starting: NSColor(srgbRed: 0.04, green: 0.46, blue: 0.38, alpha: 1),
                   ending: NSColor(srgbRed: 0.035, green: 0.15, blue: 0.15, alpha: 1))!
            .draw(in: base, angle: -72)
        NSColor.white.withAlphaComponent(0.22).setStroke()
        base.lineWidth = 4
        base.stroke()
        cg.translateBy(x: 202, y: 260)
        cg.concatenate(CGAffineTransform(a: 1, b: 0, c: 0.325, d: 1, tx: 0, ty: 0))
        let heights: [CGFloat] = [234, 360, 504]
        for (i, height) in heights.enumerated() {
            let bar = NSRect(x: CGFloat(i * 172), y: 0, width: 120, height: height)
            (i == 2 ? NSColor(srgbRed: 0.55, green: 1, blue: 0.82, alpha: 1) : .white).setFill()
            NSBezierPath(roundedRect: bar, xRadius: 27, yRadius: 27).fill()
        }
        NSGraphicsContext.restoreGraphicsState()
        let suffix = scale == 2 ? "@2x" : ""
        let url = folder.appendingPathComponent("icon_\(side)x\(side)\(suffix).png")
        try image.representation(using: .png, properties: [:])!.write(to: url)
    }
}
