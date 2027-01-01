import AppKit
import ApplicationServices
import Carbon.HIToolbox
import CoreGraphics
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers
import Vision

// Bloodrun Helper: a small background app that gives Bloodrun's computer tool
// accessibility trees, synthetic input, screenshots and OCR. It listens on a
// private Unix socket (mode 0600) passed with --socket PATH, accepts only
// connections from the same user, and exits after five idle minutes.

let kHelperBuildStamp: String = {
    if let v = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String, !v.isEmpty {
        return v
    }
    return "dev"
}()
let kHelperMagic: Int64 = 0x4252_4845_4C50 // "BRHELP"
let kIdleSeconds: Double = 300.0
let kMaxRequestBytes = 262_144

// MARK: - JSON helpers

func sendJSON(_ fd: Int32, _ obj: [String: Any]) {
    guard var line = try? JSONSerialization.data(withJSONObject: obj, options: []) else { return }
    line.append(10)
    line.withUnsafeBytes { raw in
        guard let base = raw.baseAddress else { return }
        var sent = 0
        while sent < raw.count {
            let n = Darwin.write(fd, base.advanced(by: sent), raw.count - sent)
            if n <= 0 { break }
            sent += n
        }
    }
}

func sendError(_ fd: Int32, _ message: String) {
    sendJSON(fd, ["ok": false, "error": message])
}

func argValue(_ args: [String], _ flag: String) -> String? {
    guard let i = args.firstIndex(of: flag), i + 1 < args.count else { return nil }
    return args[i + 1]
}

// MARK: - AX helpers

func axAttr(_ el: AXUIElement, _ attr: String) -> CFTypeRef? {
    var val: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(el, attr as CFString, &val)
    return err == .success ? val : nil
}

func axString(_ el: AXUIElement, _ attr: String) -> String? {
    guard let raw = axAttr(el, attr) else { return nil }
    if let s = raw as? String { return s }
    if let n = raw as? NSNumber { return n.stringValue }
    return nil
}

func axActions(_ el: AXUIElement) -> [String] {
    var names: CFArray?
    let err = AXUIElementCopyActionNames(el, &names)
    if err == .success, let arr = names as? [String] { return arr }
    return []
}

func axFrame(_ el: AXUIElement) -> CGRect? {
    guard let posVal = axAttr(el, kAXPositionAttribute as String),
          let sizeVal = axAttr(el, kAXSizeAttribute as String),
          CFGetTypeID(posVal) == AXValueGetTypeID(),
          CFGetTypeID(sizeVal) == AXValueGetTypeID() else { return nil }
    var pt = CGPoint.zero
    var sz = CGSize.zero
    guard AXValueGetValue(posVal as! AXValue, .cgPoint, &pt),
          AXValueGetValue(sizeVal as! AXValue, .cgSize, &sz) else { return nil }
    return CGRect(origin: pt, size: sz)
}

func isSecureRole(role: String, subrole: String) -> Bool {
    let r = role.lowercased()
    let s = subrole.lowercased()
    return r.contains("securetextfield") || s.contains("securetextfield") || r.contains("password") || s.contains("password")
}

/// The app that owns the top window. NSWorkspace's own answer can be old here.
func frontApp() -> NSRunningApplication? {
    let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
    for w in list where (w[kCGWindowLayer as String] as? Int) == 0 {
        if let pid = w[kCGWindowOwnerPID as String] as? pid_t, let app = NSRunningApplication(processIdentifier: pid),
           app.activationPolicy == .regular { return app }
    }
    return NSWorkspace.shared.frontmostApplication
}

/// Running apps, including ones opened a moment ago: NSWorkspace's list can be
/// behind, so the owners of all windows are added to it.
func runningApps() -> [NSRunningApplication] {
    var out = NSWorkspace.shared.runningApplications.filter { !$0.isTerminated && kill($0.processIdentifier, 0) == 0 }
    var seen = Set(out.map { $0.processIdentifier })
    let list = CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
    for w in list {
        guard let pid = w[kCGWindowOwnerPID as String] as? pid_t, seen.insert(pid).inserted,
              let app = NSRunningApplication(processIdentifier: pid), !app.isTerminated else { continue }
        out.append(app)
    }
    return out
}

func findRunningApp(_ key: String) -> NSRunningApplication? {
    let k = key.trimmingCharacters(in: .whitespacesAndNewlines)
    if k.isEmpty {
        return frontApp()
    }
    let low = k.lowercased()
    let apps = runningApps()
    for a in apps {
        if (a.bundleIdentifier ?? "").lowercased() == low { return a }
    }
    for a in apps {
        if (a.localizedName ?? "").lowercased() == low { return a }
    }
    for a in apps {
        let urlName = (a.bundleURL?.lastPathComponent ?? "")
        let noExt = urlName.hasSuffix(".app") ? String(urlName.dropLast(4)) : urlName
        if noExt.lowercased() == low || (a.executableURL?.lastPathComponent ?? "").lowercased() == low {
            return a
        }
    }
    return nil
}

func isTerminalApp(bundle: String, name: String) -> Bool {
    let b = bundle.lowercased()
    let n = name.lowercased()
    let bundles = ["com.apple.terminal", "com.googlecode.iterm2", "com.mitchellh.ghostty",
                   "com.github.wez.wezterm", "com.microsoft.vscode", "co.zeit.hyper",
                   "org.alacritty", "net.kovidgoyal.kitty", "dev.warp.", "org.tabby",
                   "com.raphaelamorim.rio", "com.termius"]
    for x in bundles where b == x || b.hasPrefix(x) { return true }
    let names = ["terminal", "iterm", "ghostty", "wezterm", "visual studio code", "warp",
                 "alacritty", "kitty", "tabby", "termius"]
    for x in names where n == x || n.contains(x) { return true }
    return false
}

func forbiddenTarget(_ app: NSRunningApplication, callerTerminal: String) -> String? {
    let bundle = (app.bundleIdentifier ?? "").lowercased()
    let name = (app.localizedName ?? "").lowercased()
    if app.processIdentifier == getpid() || bundle == (Bundle.main.bundleIdentifier ?? "").lowercased() {
        return "Bloodrun Helper itself is off limits"
    }
    if bundle.contains("bloodrun.helper") || name.contains("bloodrun helper") {
        return "Bloodrun Helper prompts are off limits"
    }
    if bundle == "com.apple.securityagent" || bundle == "com.apple.usernotificationcenter" ||
       name.contains("securityagent") || name.contains("usernotificationcenter") {
        return "system permission prompts are off limits"
    }
    let term = callerTerminal.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if !term.isEmpty && (bundle == term || name == term) {
        return "Bloodrun's own terminal window; it is off limits in every mode"
    }
    if term.isEmpty && isTerminalApp(bundle: bundle, name: name) {
        return "Bloodrun's terminal app; when the hosting terminal cannot be named exactly, every terminal app is off limits in every mode"
    }
    return nil
}

func permissionsMissing() -> Bool {
    !CGPreflightScreenCaptureAccess() || !AXIsProcessTrusted()
}

/// Shows the macOS prompts, which also adds this app to both lists in
/// System Settings. Checking alone does neither.
func askPermissions() {
    if !AXIsProcessTrusted() {
        _ = AXIsProcessTrustedWithOptions(["AXTrustedCheckOptionPrompt": true] as CFDictionary)
    }
    if !CGPreflightScreenCaptureAccess() {
        _ = CGRequestScreenCaptureAccess()
    }
}

func requirePermissions() -> String? {
    var missing: [String] = []
    if !CGPreflightScreenCaptureAccess() {
        missing.append("Bloodrun Helper needs Screen Recording: open System Settings > Privacy & Security > Screen & System Audio Recording, turn on Bloodrun Helper, then try again.")
    }
    if !AXIsProcessTrusted() {
        missing.append("Bloodrun Helper needs Accessibility: open System Settings > Privacy & Security > Accessibility (macOS 27 and later: Device Control and Data Access), turn on Bloodrun Helper, then try again.")
    }
    return missing.isEmpty ? nil : missing.joined(separator: "\n")
}

// MARK: - Displays and screenshots

struct DisplayInfo {
    let id: CGDirectDisplayID
    let frame: CGRect // top-left global points
    let pixelWidth: Int
    let pixelHeight: Int
    var dict: [String: Any] {
        ["x": Double(frame.origin.x), "y": Double(frame.origin.y),
         "w": Double(frame.width), "h": Double(frame.height),
         "pixel_w": pixelWidth, "pixel_h": pixelHeight]
    }
}

func displayPixelSize(_ id: CGDirectDisplayID) -> (Int, Int) {
    if let mode = CGDisplayCopyDisplayMode(id) {
        let pw = mode.pixelWidth
        let ph = mode.pixelHeight
        if pw > 0 && ph > 0 { return (pw, ph) }
    }
    return (Int(CGDisplayPixelsWide(id)), Int(CGDisplayPixelsHigh(id)))
}

func onlineDisplays() -> [DisplayInfo] {
    var count: UInt32 = 0
    CGGetActiveDisplayList(0, nil, &count)
    if count == 0 { count = 1 }
    var ids = [CGDirectDisplayID](repeating: 0, count: Int(count))
    CGGetActiveDisplayList(count, &ids, &count)
    var out: [DisplayInfo] = []
    for id in ids.prefix(Int(count)) {
        let b = CGDisplayBounds(id)
        let (pw, ph) = displayPixelSize(id)
        out.append(DisplayInfo(id: id, frame: b, pixelWidth: pw, pixelHeight: ph))
    }
    if out.isEmpty {
        let main = CGMainDisplayID()
        let (pw, ph) = displayPixelSize(main)
        out.append(DisplayInfo(id: main, frame: CGDisplayBounds(main), pixelWidth: pw, pixelHeight: ph))
    }
    return out
}

func windowDisplayInfo(frame: CGRect, base: DisplayInfo) -> DisplayInfo {
    let scale = base.frame.width > 0 ? Double(base.pixelWidth) / Double(base.frame.width) : 1.0
    let pw = max(1, Int((Double(frame.width) * scale).rounded()))
    let ph = max(1, Int((Double(frame.height) * scale).rounded()))
    return DisplayInfo(id: base.id, frame: frame, pixelWidth: pw, pixelHeight: ph)
}

func displayContaining(_ rect: CGRect?) -> DisplayInfo {
    let displays = onlineDisplays()
    if let r = rect {
        let center = CGPoint(x: r.midX, y: r.midY)
        for d in displays where d.frame.contains(center) { return d }
        // Largest overlap if the window spans displays.
        var best = displays[0]
        var bestArea: CGFloat = -1
        for d in displays {
            let inter = d.frame.intersection(r)
            let area = inter.isNull ? 0 : inter.width * inter.height
            if area > bestArea { bestArea = area; best = d }
        }
        return best
    }
    let mouse = CGEvent(source: nil)?.location ?? .zero
    for d in displays where d.frame.contains(mouse) { return d }
    return displays[0]
}

func frontWindowOf(_ app: NSRunningApplication) -> (AXUIElement, String)? {
    let appEl = AXUIElementCreateApplication(app.processIdentifier)
    if let focused = axAttr(appEl, kAXFocusedWindowAttribute as String),
       CFGetTypeID(focused) == AXUIElementGetTypeID() {
        let win = focused as! AXUIElement
        return (win, axString(win, kAXTitleAttribute as String) ?? "")
    }
    if let main = axAttr(appEl, kAXMainWindowAttribute as String),
       CFGetTypeID(main) == AXUIElementGetTypeID() {
        let win = main as! AXUIElement
        return (win, axString(win, kAXTitleAttribute as String) ?? "")
    }
    if let rawWins = axAttr(appEl, kAXWindowsAttribute as String) as? [AXUIElement],
       let first = rawWins.first {
        return (first, axString(first, kAXTitleAttribute as String) ?? "")
    }
    return nil
}

func scaledDimensions(_ width: Int, _ height: Int, maxSide: Int) -> (Int, Int) {
    let longest = max(width, height)
    if longest <= maxSide { return (width, height) }
    let scale = Double(maxSide) / Double(longest)
    let w = min(maxSide, max(1, Int((Double(width) * scale).rounded())))
    let h = min(maxSide, max(1, Int((Double(height) * scale).rounded())))
    return (w, h)
}

func scaledImage(_ image: CGImage, maxSide: Int) -> CGImage? {
    let (w, h) = scaledDimensions(image.width, image.height, maxSide: maxSide)
    if w == image.width && h == image.height { return image }
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    let bitmapInfo = CGImageAlphaInfo.premultipliedLast.rawValue
    guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8,
                              bytesPerRow: 0, space: colorSpace, bitmapInfo: bitmapInfo) else { return nil }
    ctx.interpolationQuality = .high
    ctx.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
    return ctx.makeImage()
}

func compressImage(_ image: CGImage, mime: String) -> (Data, Int, Int)? {
    let maxSide = 1280
    let (w, h) = scaledDimensions(image.width, image.height, maxSide: maxSide)
    guard let use = scaledImage(image, maxSide: maxSide) else { return nil }
    let data = NSMutableData()
    let type: UTType = mime == "image/png" ? .png : .jpeg
    guard let dest = CGImageDestinationCreateWithData(data, type.identifier as CFString, 1, nil) else { return nil }
    let props: [CFString: Any] = [kCGImageDestinationLossyCompressionQuality: 0.82]
    CGImageDestinationAddImage(dest, use, props as CFDictionary)
    if !CGImageDestinationFinalize(dest) { return nil }
    return (data as Data, w, h)
}

struct HelperFail: Error { let message: String }

/// The answer of a screen capture. It arrives on another thread, maybe after
/// the wait for it has ended; only the first answer counts.
final class CaptureAnswer {
    private let lock = NSLock()
    private var result: Result<(DisplayInfo, CGImage), HelperFail>?

    func finish(_ r: Result<(DisplayInfo, CGImage), HelperFail>) {
        lock.lock(); defer { lock.unlock() }
        if result == nil { result = r }
    }

    func fail(_ message: String) { finish(.failure(HelperFail(message: message))) }

    func get() -> Result<(DisplayInfo, CGImage), HelperFail>? {
        lock.lock(); defer { lock.unlock() }
        return result
    }
}

func captureWindowImage(_ app: NSRunningApplication, title: String, windowFrame: CGRect?) -> Result<(DisplayInfo, CGImage, String), HelperFail> {
    // ScreenCaptureKit needs AppKit initialized first.
    _ = NSApplication.shared
    let pid = app.processIdentifier
    let bundle = app.bundleIdentifier ?? ""
    let answer = CaptureAnswer()
    SCShareableContent.getExcludingDesktopWindows(true, onScreenWindowsOnly: true) { content, error in
        if let error = error {
            answer.fail("screen capture failed: \(error.localizedDescription)")
            return
        }
        guard let content = content else {
            answer.fail("screen capture returned no content")
            return
        }
        let owned = content.windows.filter { w in
            w.owningApplication?.processID == pid ||
            (!bundle.isEmpty && w.owningApplication?.bundleIdentifier == bundle)
        }
        let normal = owned.filter { $0.windowLayer == 0 }
        let pool = normal.isEmpty ? owned : normal
        var chosen: SCWindow?
        if !title.isEmpty {
            chosen = pool.first { ($0.title ?? "") == title }
            if chosen == nil {
                chosen = pool.first { ($0.title ?? "").localizedCaseInsensitiveContains(title) }
            }
        }
        if chosen == nil, let f = windowFrame {
            var bestArea: CGFloat = -1
            for w in pool {
                let inter = w.frame.intersection(f)
                let area = inter.isNull ? 0 : inter.width * inter.height
                if area > bestArea { bestArea = area; chosen = w }
            }
        }
        if chosen == nil { chosen = pool.first }
        guard let win = chosen else {
            answer.fail("no window found for capture in \(app.localizedName ?? bundle)")
            return
        }
        let wf = win.frame.width > 1 && win.frame.height > 1 ? win.frame : (windowFrame ?? win.frame)
        guard wf.width > 1 && wf.height > 1 else {
            answer.fail("window has no usable bounds for capture")
            return
        }
        let base = displayContaining(wf)
        let info = windowDisplayInfo(frame: wf, base: base)
        let (capW, capH) = scaledDimensions(info.pixelWidth, info.pixelHeight, maxSide: 1280)
        let display = DisplayInfo(id: info.id, frame: info.frame, pixelWidth: capW, pixelHeight: capH)
        let filter = SCContentFilter(desktopIndependentWindow: win)
        let cfg = SCStreamConfiguration()
        cfg.width = capW
        cfg.height = capH
        cfg.showsCursor = false
        cfg.captureResolution = .best
        SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg) { img, shotErr in
            if let shotErr = shotErr {
                answer.fail("screen capture failed: \(shotErr.localizedDescription)")
                return
            }
            guard let img = img else {
                answer.fail("screen capture returned no image")
                return
            }
            answer.finish(.success((display, img)))
        }
    }
    // Pump the run loop instead of blocking the main thread on a semaphore.
    let deadline = Date().addingTimeInterval(10.0)
    while answer.get() == nil && Date() < deadline {
        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.02))
    }
    switch answer.get() {
    case .none:
        return .failure(HelperFail(message: "screen capture timed out"))
    case .failure(let e)?:
        return .failure(e)
    case .success(let (info, img))?:
        return .success((info, img, "image/jpeg"))
    }
}

func captureShot(_ app: NSRunningApplication) -> Result<(DisplayInfo, Data, Int, Int), HelperFail> {
    var title = ""
    var windowFrame: CGRect?
    if let (win, t) = frontWindowOf(app) { title = t; windowFrame = axFrame(win) }
    switch captureWindowImage(app, title: title, windowFrame: windowFrame) {
    case .failure(let e):
        return .failure(e)
    case .success(let (info, img, mime)):
        guard let (data, w, h) = compressImage(img, mime: mime) else {
            return .failure(HelperFail(message: "could not encode the screenshot"))
        }
        let out = DisplayInfo(id: info.id, frame: info.frame, pixelWidth: w, pixelHeight: h)
        return .success((out, data, w, h))
    }
}

// MARK: - Stable control numbers

struct WalkedNode {
    let key: String
    let role: String
    let subrole: String
    let name: String
    let value: String
    let secure: Bool
    let frame: CGRect
    let element: AXUIElement
}

final class StableTable {
    var nextId = 1
    var keyToId: [String: Int] = [:]
    var idToKey: [Int: String] = [:]
    var idToElement: [Int: AXUIElement] = [:]
    var idToPoint: [Int: CGPoint] = [:]
    var lastUsed = Date()
}

final class StableStore {
    private var tables: [String: StableTable] = [:]
    private let lock = NSLock()

    func table(for key: String) -> StableTable {
        lock.lock(); defer { lock.unlock() }
        if let t = tables[key] {
            t.lastUsed = Date()
            return t
        }
        if tables.count >= 16 {
            if let oldest = tables.min(by: { $0.value.lastUsed < $1.value.lastUsed })?.key {
                tables.removeValue(forKey: oldest)
            }
        }
        let t = StableTable()
        tables[key] = t
        return t
    }

    func assign(table: StableTable, nodes: [WalkedNode]) -> [Int] {
        lock.lock(); defer { lock.unlock() }
        var newKeyToId: [String: Int] = [:]
        var newIdToKey: [Int: String] = [:]
        var newIdToElement: [Int: AXUIElement] = [:]
        var ids: [Int] = []
        for n in nodes {
            var id: Int? = table.keyToId[n.key]
            if id == nil {
                id = table.nextId
                table.nextId += 1
                if table.nextId > 1_000_000_000 { table.nextId = 1 }
            }
            let theId = id!
            if newKeyToId[n.key] == nil {
                newKeyToId[n.key] = theId
                newIdToKey[theId] = n.key
                newIdToElement[theId] = n.element
                ids.append(theId)
            }
        }
        table.keyToId = newKeyToId
        table.idToKey = newIdToKey
        table.idToElement = newIdToElement
        table.idToPoint = [:]
        return ids
    }

    func assignOcr(tableKey: String, boxes: [(key: String, center: CGPoint)]) -> [Int] {
        lock.lock(); defer { lock.unlock() }
        if tables[tableKey] == nil {
            if tables.count >= 16 {
                if let oldest = tables.min(by: { $0.value.lastUsed < $1.value.lastUsed })?.key {
                    tables.removeValue(forKey: oldest)
                }
            }
            tables[tableKey] = StableTable()
        }
        let table = tables[tableKey]!
        table.lastUsed = Date()
        var newKeyToId: [String: Int] = [:]
        var newIdToKey: [Int: String] = [:]
        var newIdToPoint: [Int: CGPoint] = [:]
        var ids: [Int] = []
        for b in boxes {
            var id: Int? = table.keyToId[b.key]
            if id == nil {
                id = table.nextId
                table.nextId += 1
                if table.nextId > 1_000_000_000 { table.nextId = 1 }
            }
            let theId = id!
            if newKeyToId[b.key] == nil {
                newKeyToId[b.key] = theId
                newIdToKey[theId] = b.key
                newIdToPoint[theId] = b.center
                ids.append(theId)
            }
        }
        table.keyToId = newKeyToId
        table.idToKey = newIdToKey
        table.idToElement = [:]
        table.idToPoint = newIdToPoint
        return ids
    }

    func ocrPoint(tableKey: String, id: Int) -> CGPoint? {
        lock.lock(); defer { lock.unlock() }
        return tables[tableKey]?.idToPoint[id]
    }
}

let stableStore = StableStore()

let controlRoles: Set<String> = [
    "AXButton", "AXCheckBox", "AXRadioButton", "AXTextField", "AXTextArea",
    "AXSecureTextField", "AXPopUpButton", "AXComboBox", "AXMenuButton",
    "AXMenuItem", "AXLink", "AXSlider", "AXTab", "AXHeading", "AXStaticText",
    "AXImage", "AXDisclosureTriangle", "AXIncrementor", "AXColorWell",
    "AXSearchField", "AXSplitter"
]

let kWalkAttrs: CFArray = [
    kAXRoleAttribute,
    kAXSubroleAttribute,
    kAXTitleAttribute,
    kAXDescriptionAttribute,
    kAXPositionAttribute,
    kAXSizeAttribute,
] as CFArray

func axMultiString(_ vals: [AnyObject], _ index: Int) -> String {
    guard index < vals.count else { return "" }
    let v = vals[index]
    if let s = v as? String { return s }
    if let n = v as? NSNumber { return n.stringValue }
    return ""
}

func axMultiFrame(_ vals: [AnyObject], _ posIdx: Int, _ sizeIdx: Int) -> CGRect? {
    guard posIdx < vals.count, sizeIdx < vals.count else { return nil }
    let posVal = vals[posIdx]
    let sizeVal = vals[sizeIdx]
    guard CFGetTypeID(posVal) == AXValueGetTypeID(),
          CFGetTypeID(sizeVal) == AXValueGetTypeID() else { return nil }
    var pt = CGPoint.zero
    var sz = CGSize.zero
    guard AXValueGetValue(posVal as! AXValue, .cgPoint, &pt),
          AXValueGetValue(sizeVal as! AXValue, .cgSize, &sz) else { return nil }
    return CGRect(origin: pt, size: sz)
}

func walkAX(_ root: AXUIElement, winFrame: CGRect?, maxDepth: Int, maxNodes: Int) -> (nodes: [WalkedNode], total: Int, truncated: Bool, sawPage: Bool) {
    var out: [WalkedNode] = []
    var stack: [(AXUIElement, Int)] = [(root, 0)]
    var seen = 0
    var truncated = false
    var counts: [String: Int] = [:]
    var visited = 0
    var sawPage = false
    // Web pages can be huge: stop after a while and say the list was cut.
    let giveUp = DispatchTime.now().uptimeNanoseconds + 3_000_000_000
    while let (el, depth) = stack.popLast() {
        visited += 1
        if visited % 64 == 0 && DispatchTime.now().uptimeNanoseconds > giveUp {
            truncated = true
            break
        }
        var role = ""
        var subrole = ""
        var title = ""
        var desc = ""
        var frame: CGRect?
        var multiRef: CFArray?
        if AXUIElementCopyMultipleAttributeValues(el, kWalkAttrs, [], &multiRef) == .success,
           let arr = multiRef as? [AnyObject], arr.count == 6 {
            role = axMultiString(arr, 0)
            subrole = axMultiString(arr, 1)
            title = axMultiString(arr, 2)
            desc = axMultiString(arr, 3)
            frame = axMultiFrame(arr, 4, 5)
        } else {
            role = axString(el, kAXRoleAttribute as String) ?? ""
            subrole = axString(el, kAXSubroleAttribute as String) ?? ""
            title = axString(el, kAXTitleAttribute as String) ?? ""
            desc = axString(el, kAXDescriptionAttribute as String) ?? ""
            frame = axFrame(el)
        }
        let secure = isSecureRole(role: role, subrole: subrole)
        let name = !title.isEmpty ? title : desc
        let visible = frame.map { f in
            f.width > 0.5 && f.height > 0.5 && (winFrame == nil || f.intersects(winFrame!.insetBy(dx: -30, dy: -30)))
        } ?? false
        if role == "AXWebArea" { sawPage = true }
        let keep = controlRoles.contains(role) && visible
        var value = ""
        if keep && !secure {
            value = axString(el, kAXValueAttribute as String) ?? ""
        }
        let skip = keep && role == "AXStaticText" && !secure &&
            name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty &&
            value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        if !skip {
            if keep && out.count >= maxNodes {
                truncated = true
                break
            }
            seen += 1
            if keep {
                let ident = axString(el, kAXIdentifierAttribute as String) ?? ""
                let baseKey = "\(role)|\(subrole)|\(ident)|\(title)|\(desc)"
                let ordinal = counts[baseKey, default: 0]
                counts[baseKey] = ordinal + 1
                let key = "\(baseKey)|\(ordinal)"
                out.append(WalkedNode(key: key, role: role, subrole: subrole, name: name,
                                      value: value, secure: secure, frame: frame ?? .zero, element: el))
            }
        }
        if depth < maxDepth {
            if let children = axAttr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
                for child in children.reversed() {
                    stack.append((child, depth + 1))
                }
            }
        }
    }
    return (out, seen, truncated, sawPage)
}

func currentNodes(app: NSRunningApplication, window: AXUIElement, winFrame: CGRect?) -> (tableKey: String, nodes: [WalkedNode], total: Int, truncated: Bool, ids: [Int]) {
    let title = axString(window, kAXTitleAttribute as String) ?? ""
    let tableKey = "\(app.bundleIdentifier ?? String(app.processIdentifier))|\(title)"
    let table = stableStore.table(for: tableKey)
    var result = walkAX(window, winFrame: winFrame, maxDepth: 60, maxNodes: 420)
    if result.nodes.isEmpty || (!result.sawPage && isChromiumApp(app)) {
        // Chromium browsers and Electron apps show only their own toolbar until
        // asked for the page, and then need a moment to build it. Ask and wait
        // once per running app: a tab without a page must not slow every look.
        if pageReading.firstTime(app.processIdentifier) {
            let appEl = AXUIElementCreateApplication(app.processIdentifier)
            AXUIElementSetAttributeValue(appEl, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
            AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, kCFBooleanTrue)
            let giveUp = DispatchTime.now().uptimeNanoseconds + 4_000_000_000
            repeat {
                usleep(250_000)
                result = walkAX(window, winFrame: winFrame, maxDepth: 60, maxNodes: 420)
            } while !result.sawPage && DispatchTime.now().uptimeNanoseconds < giveUp
        }
    }
    let ids = stableStore.assign(table: table, nodes: result.nodes)
    return (tableKey, result.nodes, result.total, result.truncated, ids)
}

/// Apps already asked to show their page to assistive tools.
final class PageReading {
    private let lock = NSLock()
    private var asked: Set<pid_t> = []
    func firstTime(_ pid: pid_t) -> Bool {
        lock.lock(); defer { lock.unlock() }
        return asked.insert(pid).inserted
    }
}

let pageReading = PageReading()

func isChromiumApp(_ app: NSRunningApplication) -> Bool {
    let id = app.bundleIdentifier ?? ""
    let known = ["com.brave.", "com.google.Chrome", "com.microsoft.edgemac", "company.thebrowser.",
                 "com.vivaldi.", "com.operasoftware.", "org.chromium."]
    if known.contains(where: { id.hasPrefix($0) }) { return true }
    guard let url = app.bundleURL else { return false }
    return FileManager.default.fileExists(atPath: url.appendingPathComponent("Contents/Frameworks/Electron Framework.framework").path)
}

// MARK: - User input monitor (pause on real input, Esc twice stops)

func isTapDisabled(_ type: CGEventType) -> Bool {
    return type == .tapDisabledByTimeout || type == .tapDisabledByUserInput
}

final class InputMonitor {
    static let shared = InputMonitor()
    private let lock = NSLock()
    private var lastExternalAt: UInt64 = 0
    private var lastEscAt: UInt64 = 0
    private var escCount = 0
    private var stopped = false
    private var started = false
    private var tap: CFMachPort?

    func start() {
        lock.lock()
        if started { lock.unlock(); return }
        started = true
        lock.unlock()
        Thread.detachNewThread {
            let mask = (1 << CGEventType.keyDown.rawValue) |
                       (1 << CGEventType.leftMouseDown.rawValue) |
                       (1 << CGEventType.rightMouseDown.rawValue) |
                       (1 << CGEventType.otherMouseDown.rawValue) |
                       (1 << CGEventType.leftMouseDragged.rawValue) |
                       (1 << CGEventType.scrollWheel.rawValue) |
                       (1 << CGEventType.mouseMoved.rawValue)
            let refcon = Unmanaged.passUnretained(InputMonitor.shared).toOpaque()
            guard let tap = CGEvent.tapCreate(tap: .cghidEventTap, place: .headInsertEventTap,
                                              options: .listenOnly, eventsOfInterest: CGEventMask(mask),
                                              callback: { _, type, event, refcon in
                guard let refcon = refcon else { return Unmanaged.passUnretained(event) }
                let mon = Unmanaged<InputMonitor>.fromOpaque(refcon).takeUnretainedValue()
                // macOS turns a slow tap off and says so here; it is not user input.
                if isTapDisabled(type) {
                    mon.enableTap()
                    return Unmanaged.passUnretained(event)
                }
                mon.observe(type: type, event: event)
                return Unmanaged.passUnretained(event)
            }, userInfo: refcon) else {
                InputMonitor.shared.markNotStarted()
                return
            }
            let source = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap, 0)
            CFRunLoopAddSource(CFRunLoopGetCurrent(), source, .commonModes)
            InputMonitor.shared.setTap(tap)
            InputMonitor.shared.enableTap()
            CFRunLoopRun()
        }
    }

    private func setTap(_ port: CFMachPort) {
        lock.lock(); defer { lock.unlock() }
        tap = port
    }

    private func enableTap() {
        lock.lock()
        let port = tap
        lock.unlock()
        if let port = port { CGEvent.tapEnable(tap: port, enable: true) }
    }

    private func markNotStarted() {
        lock.lock(); defer { lock.unlock() }
        started = false
    }

    func resume() {
        lock.lock(); defer { lock.unlock() }
        stopped = false
        escCount = 0
        lastEscAt = 0
    }

    private func nowNanos() -> UInt64 { DispatchTime.now().uptimeNanoseconds }

    private func observe(type: CGEventType, event: CGEvent) {
        if event.getIntegerValueField(.eventSourceUserData) == kHelperMagic { return }
        let t = nowNanos()
        lock.lock(); defer { lock.unlock() }
        lastExternalAt = t
        if type == .keyDown && event.getIntegerValueField(.keyboardEventKeycode) == 53 {
            if t - lastEscAt < 1_500_000_000 && escCount >= 1 {
                stopped = true
                escCount += 1
            } else {
                escCount = 1
            }
            lastEscAt = t
        } else if type == .leftMouseDown || type == .rightMouseDown || type == .otherMouseDown ||
                    type == .leftMouseDragged || type == .scrollWheel || type == .keyDown {
            escCount = 0
        }
    }

    func checkStopped() -> String? {
        lock.lock(); defer { lock.unlock() }
        if stopped { return "stopped: Esc was pressed twice; the user must ask again before more computer use" }
        return nil
    }

    func checkAllowed() -> String? {
        lock.lock(); defer { lock.unlock() }
        if stopped { return "stopped: Esc was pressed twice; the user must ask again before more computer use" }
        let t = nowNanos()
        if lastExternalAt > 0 && t - lastExternalAt < 800_000_000 {
            return "paused: the user just used the mouse or keyboard; ask the user before continuing"
        }
        return nil
    }
}

// MARK: - Input posting, always releasing what it holds

func postTagged(_ event: CGEvent?) {
    guard let event = event else { return }
    event.setIntegerValueField(.eventSourceUserData, value: kHelperMagic)
    event.post(tap: .cghidEventTap)
}

func checkInputTarget(isFrontmost: Bool, field: FieldCheck, checkSecure: Bool, nothingDone: String, secureAction: String = "types") -> String? {
    if !isFrontmost {
        return "the app did not come to the front; \(nothingDone)"
    }
    if checkSecure && field == .secure {
        return "the focused field is a password field; Bloodrun never \(secureAction) into password fields"
    }
    if checkSecure && field == .failed {
        return "could not check whether a password field is focused; \(nothingDone); try again"
    }
    return nil
}

func activateForInput(_ app: NSRunningApplication, checkSecure: Bool, nothingDone: String, secureAction: String = "types") -> String? {
    activate(app)
    let front = isInFront(app)
    let field = front && checkSecure ? focusedField(in: app) : .none
    return checkInputTarget(isFrontmost: front, field: field, checkSecure: checkSecure, nothingDone: nothingDone, secureAction: secureAction)
}

/// Asks the app itself, so the answer is current: keys must never go to
/// another app because of an old one.
func isInFront(_ app: NSRunningApplication) -> Bool {
    let appEl = AXUIElementCreateApplication(app.processIdentifier)
    if let front = axAttr(appEl, kAXFrontmostAttribute as String) as? Bool { return front }
    return NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier
}

func activate(_ app: NSRunningApplication) {
    if isInFront(app) { return }
    if let (win, _) = frontWindowOf(app) {
        AXUIElementPerformAction(win, kAXRaiseAction as CFString)
    }
    app.activate(options: [])
    usleep(90_000)
    if isInFront(app) { return }
    // macOS 14 and later may ignore that request from a background app. The
    // Accessibility permission allows asking the app itself to come forward.
    let appEl = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetAttributeValue(appEl, kAXFrontmostAttribute as CFString, kCFBooleanTrue)
    for _ in 0..<20 {
        usleep(50_000)
        if isInFront(app) { break }
    }
    usleep(90_000)
}

func postMouse(_ type: CGEventType, _ point: CGPoint, _ button: CGMouseButton) {
    let src = CGEventSource(stateID: .hidSystemState)
    let ev = CGEvent(mouseEventSource: src, mouseType: type, mouseCursorPosition: point, mouseButton: button)
    postTagged(ev)
}

func postMouseClick(_ point: CGPoint, count: Int) -> String? {
    let src = CGEventSource(stateID: .hidSystemState)
    postMouse(.mouseMoved, point, .left)
    usleep(15_000)
    var heldDown = false
    defer {
        if heldDown { postMouse(.leftMouseUp, point, .left) }
    }
    for i in 1...max(1, count) {
        if let down = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: point, mouseButton: .left) {
            down.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            postTagged(down)
            heldDown = true
        }
        usleep(20_000)
        if let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: point, mouseButton: .left) {
            up.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            postTagged(up)
            heldDown = false
        }
        usleep(55_000)
    }
    return nil
}

func postDrag(from: CGPoint, to: CGPoint) -> String? {
    let src = CGEventSource(stateID: .hidSystemState)
    postMouse(.mouseMoved, from, .left)
    usleep(20_000)
    guard let down = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: from, mouseButton: .left) else {
        return "could not create drag event"
    }
    postTagged(down)
    defer {
        if let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: to, mouseButton: .left) {
            postTagged(up)
        }
    }
    let steps = 12
    for i in 1...steps {
        let f = CGFloat(i) / CGFloat(steps)
        let p = CGPoint(x: from.x + (to.x - from.x) * f, y: from.y + (to.y - from.y) * f)
        if let drag = CGEvent(mouseEventSource: src, mouseType: .leftMouseDragged, mouseCursorPosition: p, mouseButton: .left) {
            postTagged(drag)
        }
        usleep(12_000)
    }
    return nil
}

func keyCodeFor(_ name: String) -> CGKeyCode? {
    let table: [String: CGKeyCode] = [
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
        "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
        "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26, "8": 28, "0": 29, "o": 31,
        "u": 32, "i": 34, "p": 35, "return": 36, "enter": 36, "l": 37, "j": 38, "k": 40,
        "n": 45, "m": 46, "tab": 48, "space": 49, "grave": 50, "`": 50, "backspace": 51,
        "escape": 53, "esc": 53, "delete": 117, "left": 123, "right": 124, "down": 125,
        "up": 126, "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
        "comma": 43, ",": 43, "period": 47, ".": 47, "slash": 44, "/": 44,
        "minus": 27, "-": 27, "equal": 24, "=": 24, "bracketleft": 33, "[": 33,
        "bracketright": 30, "]": 30, "backslash": 42, "\\": 42,
        "semicolon": 41, ";": 41, "quote": 39, "'": 39,
        "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
        "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111
    ]
    return table[name]
}

func modifierKeyCode(_ name: String) -> (CGKeyCode, CGEventFlags)? {
    switch name {
    case "cmd": return (55, .maskCommand)
    case "shift": return (56, .maskShift)
    case "alt": return (58, .maskAlternate)
    case "ctrl": return (59, .maskControl)
    default: return nil
    }
}

func postKey(_ chord: String) -> String? {
    let parts = chord.lowercased().split(separator: "+").map { String($0).trimmingCharacters(in: .whitespaces) }
    if parts.isEmpty { return "empty key" }
    let mainName = parts.last!
    guard let code = keyCodeFor(mainName) else { return "unknown key \"\(mainName)\"" }
    var mods: [(CGKeyCode, CGEventFlags)] = []
    for p in parts.dropLast() {
        guard let m = modifierKeyCode(p) else { return "unknown modifier \"\(p)\"" }
        mods.append(m)
    }
    let src = CGEventSource(stateID: .hidSystemState)
    var flags: CGEventFlags = []
    var pressed: [CGEventFlags] = []
    var pressedUp: [CGKeyCode] = []
    defer {
        for codeUp in pressedUp.reversed() {
            if let up = CGEvent(keyboardEventSource: src, virtualKey: codeUp, keyDown: false) {
                up.flags = []
                postTagged(up)
            }
        }
    }
    for (mc, mf) in mods {
        if let down = CGEvent(keyboardEventSource: src, virtualKey: mc, keyDown: true) {
            postTagged(down)
            pressedUp.append(mc)
        }
        flags.insert(mf)
        pressed.append(mf)
        usleep(8_000)
    }
    if let down = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: true) {
        down.flags = flags
        postTagged(down)
    }
    usleep(12_000)
    if let up = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: false) {
        up.flags = flags
        postTagged(up)
    }
    for _ in pressed { usleep(4_000) }
    return nil
}

func postText(_ text: String) -> String? {
    let src = CGEventSource(stateID: .hidSystemState)
    let units = Array(text.utf16)
    var i = 0
    let chunk = 16
    while i < units.count {
        let end = min(i + chunk, units.count)
        let slice = Array(units[i..<end])
        if let down = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true),
           let up = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false) {
            down.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: slice)
            up.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: slice)
            postTagged(down)
            usleep(2_000)
            postTagged(up)
        } else {
            return "could not create keyboard events"
        }
        i = end
        usleep(2_000)
    }
    return nil
}

/// What is known about the field that would receive the keys.
enum FieldCheck: Equatable {
    case plain
    case secure
    /// Nothing has the focus, or the app does not describe it.
    case none
    /// macOS or the app failed to answer.
    case failed
}

func isNoAnswerError(_ err: AXError) -> Bool {
    return err == .noValue || err == .attributeUnsupported || err == .notImplemented
}

/// Role and subrole of one element. A failed read is never taken as "plain".
func fieldCheck(roleError: AXError, role: String, subroleError: AXError, subrole: String) -> FieldCheck {
    if isSecureRole(role: role, subrole: subrole) { return .secure }
    for err in [roleError, subroleError] where err != .success && !isNoAnswerError(err) { return .failed }
    return roleError == .success ? .plain : .none
}

/// Joins the app's own answer with the system-wide one. `secureInput` is
/// macOS's own sign that a password field is in use; another app can leave it
/// on, so it only counts when no field could be read.
func combineFieldChecks(app: FieldCheck, system: FieldCheck, secureInput: Bool) -> FieldCheck {
    if app == .secure || system == .secure { return .secure }
    if app == .plain || (app == .none && system == .plain) { return .plain }
    if secureInput { return .secure }
    return app == .failed ? .failed : .none
}

func focusedFieldCheck(from root: AXUIElement) -> FieldCheck {
    var raw: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(root, kAXFocusedUIElementAttribute as CFString, &raw)
    if err != .success { return isNoAnswerError(err) ? .none : .failed }
    guard let raw = raw, CFGetTypeID(raw) == AXUIElementGetTypeID() else { return .none }
    let el = raw as! AXUIElement
    AXUIElementSetMessagingTimeout(el, 1.0)
    var roleRaw: CFTypeRef?
    var subRaw: CFTypeRef?
    let roleErr = AXUIElementCopyAttributeValue(el, kAXRoleAttribute as CFString, &roleRaw)
    let subErr = AXUIElementCopyAttributeValue(el, kAXSubroleAttribute as CFString, &subRaw)
    return fieldCheck(roleError: roleErr, role: roleRaw as? String ?? "",
                      subroleError: subErr, subrole: subRaw as? String ?? "")
}

/// The focused field may belong to another process, such as a password sheet,
/// so it is checked whoever owns it.
func focusedField(in app: NSRunningApplication) -> FieldCheck {
    let appEl = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(appEl, 1.0)
    var result = FieldCheck.failed
    for attempt in 0..<2 {
        if attempt > 0 { usleep(100_000) }
        result = combineFieldChecks(app: focusedFieldCheck(from: appEl),
                                    system: focusedFieldCheck(from: AXUIElementCreateSystemWide()),
                                    secureInput: IsSecureEventInputEnabled())
        if result != .failed { break }
    }
    return result
}

// MARK: - Request handling

func handleRequest(_ req: [String: Any]) -> [String: Any] {
    let op = (req["op"] as? String) ?? ""
    if op == "quit" {
        return ["ok": true]
    }
    if op == "ask" {
        askPermissions()
    }
    if op == "status" || op == "ask" {
        return ["ok": true, "ax": AXIsProcessTrusted(), "screen": CGPreflightScreenCaptureAccess(),
                "pid": Int(getpid()), "stamp": kHelperBuildStamp]
    }
    if op == "resume" {
        InputMonitor.shared.resume()
        InputMonitor.shared.start()
        return ["ok": true]
    }
    InputMonitor.shared.start()
    if op == "apps" {
        let front = frontApp()?.processIdentifier
        var list: [[String: Any]] = []
        for a in runningApps() {
            guard a.activationPolicy == .regular else { continue }
            guard let name = a.localizedName, !name.isEmpty else { continue }
            let bundle = a.bundleIdentifier ?? ""
            if bundle.contains("bloodrun.helper") || a.processIdentifier == getpid() { continue }
            list.append(["name": name, "bundle": bundle, "front": a.processIdentifier == front])
        }
        return ["ok": true, "apps": list]
    }
    let appKey = (req["app"] as? String) ?? ""
    guard let app = findRunningApp(appKey) else {
        return ["ok": false, "error": "app is not running: \(appKey.isEmpty ? "front app" : appKey)"]
    }
    if let bad = forbiddenTarget(app, callerTerminal: (req["terminal"] as? String) ?? "") {
        return ["ok": false, "error": "refused: \(bad)"]
    }
    if op == "resolve" {
        return ["ok": true, "name": app.localizedName ?? app.bundleIdentifier ?? "", "bundle": app.bundleIdentifier ?? ""]
    }

    let permErr = requirePermissions()
    if let e = permErr { return ["ok": false, "error": e] }
    if op == "shot" || op == "ocr" || op == "look" {
        if let stopped = InputMonitor.shared.checkStopped() { return ["ok": false, "error": stopped] }
    } else {
        if let paused = InputMonitor.shared.checkAllowed() { return ["ok": false, "error": paused] }
    }

    if op == "shot" {
        switch captureShot(app) {
        case .failure(let e):
            return ["ok": false, "error": e.message]
        case .success(let (display, data, w, h)):
            let title: String
            if let (win, _) = frontWindowOf(app) { title = axString(win, kAXTitleAttribute as String) ?? "" } else { title = "" }
            return ["ok": true, "app": app.localizedName ?? app.bundleIdentifier ?? "",
                    "window": title, "display": display.dict,
                    "mime": "image/jpeg", "width": w, "height": h,
                    "data": data.base64EncodedString()]
        }
    }

    if op == "ocr" {
        var windowFrame: CGRect?
        var title = ""
        if let (win, t) = frontWindowOf(app) { windowFrame = axFrame(win); title = t }
        let shot = captureWindowImage(app, title: title, windowFrame: windowFrame)
        let display: DisplayInfo
        let img: CGImage
        switch shot {
        case .failure(let e):
            return ["ok": false, "error": e.message]
        case .success(let (info, image, _)):
            display = info
            img = image
        }
        var recognized: [(key: String, text: String, frame: CGRect)] = []
        var seenTotal = 0
        var truncated = false
        let request = VNRecognizeTextRequest { request, _ in
            guard let obs = request.results as? [VNRecognizedTextObservation] else { return }
            var counts: [String: Int] = [:]
            for o in obs {
                guard let cand = o.topCandidates(1).first else { continue }
                let text = cand.string.trimmingCharacters(in: .whitespacesAndNewlines)
                if text.isEmpty { continue }
                seenTotal += 1
                if recognized.count >= 300 {
                    truncated = true
                    continue
                }
                let bb = o.boundingBox
                let x = Double(display.frame.origin.x) + Double(bb.minX) * Double(display.frame.width)
                let y = Double(display.frame.origin.y) + (1.0 - Double(bb.maxY)) * Double(display.frame.height)
                let w = Double(bb.width) * Double(display.frame.width)
                let h = Double(bb.height) * Double(display.frame.height)
                let ord = counts[text, default: 0]
                counts[text] = ord + 1
                let key = "ocr|\(text)|\(ord)"
                recognized.append((key: key, text: text, frame: CGRect(x: x, y: y, width: w, height: h)))
            }
        }
        request.recognitionLevel = .fast
        request.usesLanguageCorrection = false
        if #available(macOS 13.0, *) {
            request.automaticallyDetectsLanguage = false
        }
        let ocrImage = scaledImage(img, maxSide: 1280) ?? img
        let handler = VNImageRequestHandler(cgImage: ocrImage, options: [:])
        do {
            try handler.perform([request])
        } catch {
            return ["ok": false, "error": "text recognition failed: \(error.localizedDescription)"]
        }
        let ocrKey = "\(app.bundleIdentifier ?? String(app.processIdentifier))|\(title)|ocr"
        let boxes = recognized.map { (key: $0.key, center: CGPoint(x: $0.frame.midX, y: $0.frame.midY)) }
        let ids = stableStore.assignOcr(tableKey: ocrKey, boxes: boxes)
        var items: [[String: Any]] = []
        for (i, box) in recognized.enumerated() where i < ids.count {
            let fr = box.frame
            items.append(["n": ids[i], "role": "OCR text", "name": box.text, "value": "",
                          "secure": false, "ocr": true,
                          "x": Double(fr.origin.x), "y": Double(fr.origin.y),
                          "w": Double(fr.width), "h": Double(fr.height)])
        }
        return ["ok": true, "app": app.localizedName ?? "", "bundle": app.bundleIdentifier ?? "",
                "window": title, "display": display.dict, "from_ocr": true,
                "truncated": truncated, "total": max(seenTotal, items.count), "items": items]
    }

    // type and key only need the app brought forward and a secure-field check;
    // skipping the AX tree walk avoids up to 3s of wasted IPC per call.
    if op == "type" {
        let text = (req["text"] as? String) ?? ""
        if let e = activateForInput(app, checkSecure: true, nothingDone: "nothing was typed", secureAction: "types") {
            return ["ok": false, "error": e]
        }
        if let e = postText(text) { return ["ok": false, "error": e] }
        return ["ok": true]
    }

    if op == "key" {
        let chord = (req["key"] as? String) ?? ""
        if let e = activateForInput(app, checkSecure: true, nothingDone: "no key was pressed", secureAction: "sends keys") {
            return ["ok": false, "error": e]
        }
        if let e = postKey(chord) { return ["ok": false, "error": e] }
        return ["ok": true]
    }

    guard let (window, title) = frontWindowOf(app) else {
        return ["ok": false, "error": "app has no window: \(app.localizedName ?? app.bundleIdentifier ?? "")"]
    }
    let tableKey = "\(app.bundleIdentifier ?? String(app.processIdentifier))|\(title)"
    let ocrTableKey = "\(app.bundleIdentifier ?? String(app.processIdentifier))|\(title)|ocr"
    let rolesWithPress: Set<String> = ["AXButton", "AXCheckBox", "AXRadioButton", "AXLink", "AXMenuItem", "AXTab", "AXPopUpButton", "AXDisclosureTriangle"]

    // Fast path for click: reuse the cached AXUIElement or OCR point without
    // re-walking the entire AX tree when it is still live.
    if op == "click" {
        let n = (req["n"] as? Int) ?? 0
        if let cachedEl = stableStore.table(for: tableKey).idToElement[n],
           let cachedRole = axString(cachedEl, kAXRoleAttribute as String) {
            if let e = activateForInput(app, checkSecure: false, nothingDone: "nothing was clicked") {
                return ["ok": false, "error": e]
            }
            if rolesWithPress.contains(cachedRole) && axActions(cachedEl).contains(kAXPressAction as String),
               AXUIElementPerformAction(cachedEl, kAXPressAction as CFString) == .success {
                return ["ok": true]
            }
            if let fr = axFrame(cachedEl), fr.width > 0.5, fr.height > 0.5 {
                if let e = postMouseClick(CGPoint(x: fr.midX, y: fr.midY), count: 1) {
                    return ["ok": false, "error": e]
                }
                return ["ok": true]
            }
        }
        if let p = stableStore.ocrPoint(tableKey: ocrTableKey, id: n) {
            if let e = activateForInput(app, checkSecure: false, nothingDone: "nothing was clicked") {
                return ["ok": false, "error": e]
            }
            if let e = postMouseClick(p, count: 1) { return ["ok": false, "error": e] }
            return ["ok": true]
        }
    }

    let winFrame = axFrame(window)
    let (_, nodes, total, truncated, ids) = currentNodes(app: app, window: window, winFrame: winFrame)

    if op == "look" {
        let base = displayContaining(winFrame)
        let display = winFrame.map { windowDisplayInfo(frame: $0, base: base) } ?? base
        var items: [[String: Any]] = []
        for (i, n) in nodes.enumerated() where i < ids.count {
            items.append(["n": ids[i], "role": n.role, "name": n.name,
                          "value": n.secure ? "" : n.value, "secure": n.secure, "ocr": false,
                          "x": Double(n.frame.origin.x), "y": Double(n.frame.origin.y),
                          "w": Double(n.frame.size.width), "h": Double(n.frame.size.height)])
        }
        return ["ok": true, "app": app.localizedName ?? "", "bundle": app.bundleIdentifier ?? "",
                "window": title, "display": display.dict,
                "truncated": truncated, "total": max(total, items.count),
                "from_ocr": false, "items": items]
    }

    func elementFor(_ id: Int) -> (WalkedNode, AXUIElement)? {
        let table = stableStore.table(for: tableKey)
        guard let el = table.idToElement[id] else { return nil }
        for n in nodes {
            if table.keyToId[n.key] == id { return (n, el) }
        }
        return nil
    }

    func pointForControl(_ id: Int) -> CGPoint? {
        if let (node, _) = elementFor(id) {
            return CGPoint(x: node.frame.midX, y: node.frame.midY)
        }
        return stableStore.ocrPoint(tableKey: ocrTableKey, id: id)
    }

    if op == "click" {
        let n = (req["n"] as? Int) ?? 0
        if let (node, el) = elementFor(n) {
            _ = el
            if let e = activateForInput(app, checkSecure: false, nothingDone: "nothing was clicked") {
                return ["ok": false, "error": e]
            }
            var pressed = false
            if rolesWithPress.contains(node.role) && axActions(node.element).contains(kAXPressAction as String) {
                if AXUIElementPerformAction(node.element, kAXPressAction as CFString) == .success {
                    pressed = true
                }
            }
            if !pressed {
                let p = CGPoint(x: node.frame.midX, y: node.frame.midY)
                if let e = postMouseClick(p, count: 1) { return ["ok": false, "error": e] }
            }
            return ["ok": true]
        }
        if let p = stableStore.ocrPoint(tableKey: ocrTableKey, id: n) {
            if let e = activateForInput(app, checkSecure: false, nothingDone: "nothing was clicked") {
                return ["ok": false, "error": e]
            }
            if let e = postMouseClick(p, count: 1) { return ["ok": false, "error": e] }
            return ["ok": true]
        }
        return ["ok": false, "error": "control \(n) is gone; use look again"]
    }

    if op == "drag" {
        let fromId = (req["from"] as? Int) ?? 0
        let toId = (req["to"] as? Int) ?? 0
        guard let p1 = pointForControl(fromId) else { return ["ok": false, "error": "control \(fromId) is gone; use look again"] }
        guard let p2 = pointForControl(toId) else { return ["ok": false, "error": "control \(toId) is gone; use look again"] }
        if let e = activateForInput(app, checkSecure: false, nothingDone: "nothing was dragged") {
            return ["ok": false, "error": e]
        }
        if let e = postDrag(from: p1, to: p2) { return ["ok": false, "error": e] }
        return ["ok": true]
    }

    if op == "scroll" {
        let n = (req["n"] as? Int) ?? 0
        let dx = (req["dx"] as? Int) ?? 0
        let dy = (req["dy"] as? Int) ?? 0
        var point = CGPoint(x: (winFrame ?? .zero).midX, y: (winFrame ?? .zero).midY)
        if n > 0 {
            guard let p = pointForControl(n) else { return ["ok": false, "error": "control \(n) is gone; use look again"] }
            point = p
        }
        if let e = activateForInput(app, checkSecure: false, nothingDone: "nothing was scrolled") {
            return ["ok": false, "error": e]
        }
        postMouse(.mouseMoved, point, .left)
        usleep(20_000)
        let src = CGEventSource(stateID: .hidSystemState)
        if let ev = CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 2,
                            wheel1: Int32(-dy), wheel2: Int32(-dx), wheel3: 0) {
            postTagged(ev)
        }
        return ["ok": true, "dx": dx, "dy": dy]
    }

    return ["ok": false, "error": "unknown action: \(op)"]
}

// MARK: - Unix socket server

func currentUID() -> uid_t { getuid() }

func serve(socketPath: String) -> Never {
    signal(SIGPIPE, SIG_IGN)
    umask(0o077)
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let pathBytes = Array(socketPath.utf8)
    guard pathBytes.count < MemoryLayout.size(ofValue: addr.sun_path) else {
        fputs("Bloodrun Helper: socket path is too long\n", stderr)
        exit(1)
    }
    unlink(socketPath)
    withUnsafeMutableBytes(of: &addr.sun_path) { raw in
        for (i, b) in pathBytes.enumerated() { raw[i] = b }
        raw[pathBytes.count] = 0
    }
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    if fd < 0 {
        fputs("Bloodrun Helper: could not create socket\n", stderr)
        exit(1)
    }
    let bindResult = withUnsafePointer(to: &addr) { ptr -> Int32 in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
            bind(fd, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    if bindResult != 0 {
        fputs("Bloodrun Helper: could not bind socket\n", stderr)
        exit(1)
    }
    chmod(socketPath, 0o600)
    if listen(fd, 8) != 0 {
        fputs("Bloodrun Helper: could not listen\n", stderr)
        exit(1)
    }
    InputMonitor.shared.start()
    var lastActivity = Date()
    while true {
        var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
        let ready = poll(&pfd, 1, 1000)
        if ready <= 0 {
            if Date().timeIntervalSince(lastActivity) > kIdleSeconds {
                unlink(socketPath)
                exit(0)
            }
            continue
        }
        let client = accept(fd, nil, nil)
        if client < 0 { continue }
        lastActivity = Date()
        var peerUID: uid_t = 0
        var peerGID: gid_t = 0
        if getpeereid(client, &peerUID, &peerGID) != 0 || peerUID != currentUID() {
            close(client)
            continue
        }
        var buffer = Data()
        var tmp = [UInt8](repeating: 0, count: 4096)
        var gotLine = false
        let readDeadline = Date().addingTimeInterval(2.0)
        while buffer.count < kMaxRequestBytes {
            let remainingMs = Int32(max(0.0, min(2.0, readDeadline.timeIntervalSinceNow) * 1000.0))
            if remainingMs <= 0 { break }
            var cpfd = pollfd(fd: client, events: Int16(POLLIN), revents: 0)
            let prepared = poll(&cpfd, 1, remainingMs)
            if prepared <= 0 { break }
            let n = tmp.withUnsafeMutableBytes { raw -> Int in
                Darwin.read(client, raw.baseAddress!, raw.count)
            }
            if n <= 0 { break }
            buffer.append(contentsOf: tmp[0..<n])
            if buffer.contains(10) { gotLine = true; break }
        }
        if !gotLine {
            sendError(client, "request is empty, too large or timed out")
            close(client)
            continue
        }
        let lineData = buffer.split(separator: 10, maxSplits: 1, omittingEmptySubsequences: false).first ?? Data()
        do {
            if let obj = try JSONSerialization.jsonObject(with: Data(lineData)) as? [String: Any] {
                let reply = handleRequest(obj)
                let op = (obj["op"] as? String) ?? ""
                // macOS applies a new permission only to a fresh process, so
                // stop while one is missing; the next request starts a new one.
                // The socket goes first so nobody connects to a stopping helper.
                let stop = op == "quit" || (op != "ask" && permissionsMissing())
                if stop { unlink(socketPath) }
                sendJSON(client, reply)
                if stop {
                    close(client)
                    exit(0)
                }
            } else {
                sendError(client, "request must be a JSON object")
            }
        } catch {
            sendError(client, "request is not valid JSON")
        }
        close(client)
    }
}

#if !HELPER_TEST
@main
enum BloodrunHelperMain {
    static func main() {
        let args = Array(CommandLine.arguments.dropFirst())
        if let i = args.firstIndex(of: "--status") {
            _ = i
            let obj: [String: Any] = ["ok": true, "ax": AXIsProcessTrusted(),
                                      "screen": CGPreflightScreenCaptureAccess(),
                                      "pid": Int(getpid()), "stamp": kHelperBuildStamp]
            if let d = try? JSONSerialization.data(withJSONObject: obj, options: []),
               let s = String(data: d, encoding: .utf8) {
                print(s)
            }
            return
        }
        guard let socketPath = argValue(args, "--socket"), !socketPath.isEmpty else {
            fputs("Usage: Bloodrun Helper --socket PATH\n", stderr)
            exit(2)
        }
        _ = NSApplication.shared
        InputMonitor.shared.start()
        serve(socketPath: socketPath)
    }
}
#endif
