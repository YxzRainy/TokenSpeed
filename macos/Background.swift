import AppKit

let folder = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
for scale in [1, 2] {
    let w = 640, h = 352
    let image = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: w * scale, pixelsHigh: h * scale,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
        colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    let context = NSGraphicsContext(bitmapImageRep: image)!
    NSGraphicsContext.current = context
    context.cgContext.scaleBy(x: CGFloat(scale), y: CGFloat(scale))
    let ink = NSColor(srgbRed: 0.09, green: 0.15, blue: 0.14, alpha: 1)
    let teal = NSColor(srgbRed: 0.08, green: 0.46, blue: 0.38, alpha: 1)
    let muted = NSColor(srgbRed: 0.28, green: 0.36, blue: 0.34, alpha: 1)
    let mist = NSColor(srgbRed: 0.92, green: 0.96, blue: 0.95, alpha: 1)
    NSGradient(starting: .white, ending: mist)!.draw(in: NSRect(x: 0, y: 0, width: w, height: h), angle: -90)
    func label(_ text: String, y: CGFloat, size: CGFloat, weight: NSFont.Weight, color: NSColor, offset: CGFloat = 0) {
        let attributes: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: size, weight: weight),
                                                         .foregroundColor: color]
        let str = text as NSString
        let width = str.size(withAttributes: attributes).width
        str.draw(at: NSPoint(x: round(320 + offset - width / 2), y: y), withAttributes: attributes)
    }
    label("TokenSpeed", y: 279, size: 29, weight: .bold, color: ink, offset: 23)
    NSGraphicsContext.saveGraphicsState()
    context.cgContext.translateBy(x: 211, y: 283)
    context.cgContext.concatenate(CGAffineTransform(a: 1, b: 0, c: 0.325, d: 1, tx: 0, ty: 0))
    teal.setFill()
    for (i, height) in [12,19,26].enumerated() {
        NSBezierPath(roundedRect: NSRect(x: i*9,y: 0,width: 6,height: height), xRadius: 1.5, yRadius: 1.5).fill()
    }
    NSGraphicsContext.restoreGraphicsState()
    label("将 TokenSpeed 拖到右侧的「应用程序」文件夹", y: 245, size: 15, weight: .regular, color: muted)
    let arrow = NSBezierPath()
    arrow.move(to: NSPoint(x: 293, y: 152))
    arrow.line(to: NSPoint(x: 347, y: 152))
    arrow.move(to: NSPoint(x: 334, y: 165))
    arrow.line(to: NSPoint(x: 347, y: 152))
    arrow.line(to: NSPoint(x: 334, y: 139))
    arrow.lineWidth = 3.7
    arrow.lineCapStyle = .round
    arrow.lineJoinStyle = .round
    teal.setStroke()
    arrow.stroke()
    label("Apple Silicon   ·   macOS 13+", y: 21, size: 12, weight: .medium, color: muted)
    NSGraphicsContext.restoreGraphicsState()
    image.size = NSSize(width: w, height: h)
    let path = folder.appendingPathComponent(scale == 1 ? "background.png" : "background@2x.png")
    try image.representation(using: .png, properties: [:])!.write(to: path)
}
