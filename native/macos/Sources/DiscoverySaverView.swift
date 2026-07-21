import ScreenSaver
import WebKit

// macOS screensaver: a ScreenSaverView that hosts a WKWebView rendering the
// bundled hal.html, and pushes a native stats snapshot into the page once a
// second via window.HALsetData. NSPrincipalClass in Info.plist points here.
@objc(DiscoverySaverView)
final class DiscoverySaverView: ScreenSaverView {

    private var webView: WKWebView!
    private let stats = Stats()
    private var ready = false

    override init?(frame: NSRect, isPreview: Bool) {
        super.init(frame: frame, isPreview: isPreview)
        setup()
    }
    required init?(coder: NSCoder) {
        super.init(coder: coder)
        setup()
    }

    private func setup() {
        animationTimeInterval = 1.0
        wantsLayer = true
        layer?.backgroundColor = NSColor.black.cgColor

        let cfg = WKWebViewConfiguration()
        cfg.suppressesIncrementalRendering = false
        // WebKit decides the legacyScreenSaver appex's page is invisible/inactive
        // and suspends the WebContent process moments after load, freezing the
        // page on its first frame (no JS timers, no CSS animation, no data
        // pushes — verified live on macOS 26: WebContent CPU flatlines and every
        // screenshot is byte-identical). The old `_alwaysRunsAtForegroundPriority`
        // escape hatch is gone from macOS 26's WebKit; its replacement is the
        // public inactiveSchedulingPolicy (macOS 14+) plus a few private
        // suppression toggles, each guarded by responds(to:) so a future WebKit
        // removing one degrades gracefully instead of throwing through KVC.
        let prefs = cfg.preferences
        if #available(macOS 14.0, *) { prefs.inactiveSchedulingPolicy = .none }
        if prefs.responds(to: Selector(("_setPageVisibilityBasedProcessSuppressionEnabled:"))) {
            prefs.setValue(false, forKey: "pageVisibilityBasedProcessSuppressionEnabled")
        }
        if prefs.responds(to: Selector(("_setAppNapEnabled:"))) {
            prefs.setValue(false, forKey: "appNapEnabled")
        }
        if prefs.responds(to: Selector(("_setHiddenPageDOMTimerThrottlingEnabled:"))) {
            prefs.setValue(false, forKey: "hiddenPageDOMTimerThrottlingEnabled")
        }
        webView = WKWebView(frame: bounds, configuration: cfg)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = navDelegate
        if #available(macOS 12.0, *) { webView.underPageBackgroundColor = .black }
        // Same fight, view-level: don't let an "occluded" window mark the page hidden.
        if webView.responds(to: Selector(("_setWindowOcclusionDetectionEnabled:"))) {
            webView.setValue(false, forKey: "windowOcclusionDetectionEnabled")
        }
        addSubview(webView)

        if let url = Bundle(for: type(of: self)).url(forResource: "hal", withExtension: "html") {
            webView.loadFileURL(url, allowingReadAccessTo: url.deletingLastPathComponent())
        }
    }

    // mark ready once the page finishes loading, then push immediately
    private lazy var navDelegate = NavDelegate { [weak self] in
        guard let self else { return }
        self.ready = true
        // Software glitch: hal.html's emulation of the Linux kiosk's hardware
        // panel flicker (random blackouts + scene change on return). Skip it in
        // the tiny System Settings preview where dropouts just look broken.
        if !self.isPreview {
            self.webView.evaluateJavaScript("window.HALsetGlitch(true)", completionHandler: nil)
        }
        self.push()
    }

    override func startAnimation() {
        super.startAnimation()
        // animateOneFrame fires at animationTimeInterval (1s) — drive pushes there
    }

    override func animateOneFrame() {
        super.animateOneFrame()
        push()
    }

    override func stopAnimation() {
        super.stopAnimation()
    }

    private func push() {
        guard ready, let json = stats.snapshotJSON() else { return }
        // valid JSON is a valid JS object literal → call HALsetData with it directly
        webView.evaluateJavaScript("window.HALsetData(\(json))", completionHandler: nil)
    }

    override var hasConfigureSheet: Bool { false }
    override var configureSheet: NSWindow? { nil }
}

// Small navigation delegate that fires a callback on first successful load.
private final class NavDelegate: NSObject, WKNavigationDelegate {
    private let onReady: () -> Void
    init(_ onReady: @escaping () -> Void) { self.onReady = onReady }
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { onReady() }
}
