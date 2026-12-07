pragma Singleton

import QtQuick
import Quickshell
import Quickshell.Io
import "TapasyaLogic.js" as TapasyaLogic

// Read-only local status client for Tapasya (GET http://127.0.0.1:8765/v1/status).
// Polls lightweight JSON over loopback XMLHttpRequest with bounded timeouts,
// single in-flight request guarding, and explicit fresh/stale/unavailable tracking.
Singleton {
    id: root

    property string settingsPath: (Quickshell.env("XDG_CONFIG_HOME") || (Quickshell.env("HOME") + "/.config"))
        + "/quickshell/rice-settings.json"
    property bool autoPoll: true

    property var settings: TapasyaLogic.defaultSettings()
    readonly property bool enabled: root.settings.enabled === true
    readonly property string endpoint: root.settings.endpoint
    readonly property int pollIntervalMs: root.settings.pollIntervalMs
    readonly property int requestTimeoutMs: root.settings.requestTimeoutMs
    readonly property int staleAfterMs: root.settings.staleAfterMs
    readonly property int unavailableAfterMs: root.settings.unavailableAfterMs

    property var _state: TapasyaLogic.createInitialState()
    property var _display: TapasyaLogic.deriveDisplayData(root._state, Date.now())
    property bool _inFlight: false
    property int _requestSeq: 0
    property var _activeXhr: null

    // Public read-only status properties consumed by TapasyaPill & TapasyaPopup
    readonly property string availability: root._display.availability
    readonly property string availabilityLabel: root._display.availabilityLabel
    readonly property bool hasData: root._display.hasData
    readonly property bool isFresh: root._display.isFresh
    readonly property bool isStale: root._display.isStale
    readonly property bool isUnavailable: root._display.isUnavailable
    readonly property bool isLoading: root._display.isLoading
    readonly property string day: root._display.day
    readonly property real studiedMinutes: root._display.studiedMinutes
    readonly property real goalMinutes: root._display.goalMinutes
    readonly property bool hasGoal: root._display.hasGoal
    readonly property real remainingMinutes: root._display.remainingMinutes
    readonly property real overshootMinutes: root._display.overshootMinutes
    readonly property bool goalCompleted: root._display.goalCompleted
    readonly property real progress: root._display.progress
    readonly property var completionPercent: root._display.completionPercent
    readonly property bool hasFocusMode: root._display.hasFocusMode
    readonly property string focusMode: root._display.focusMode
    readonly property bool hasLockedState: root._display.hasLockedState
    readonly property bool locked: root._display.locked
    readonly property bool hasOverrideState: root._display.hasOverrideState
    readonly property bool overrideActive: root._display.overrideActive
    readonly property string overrideState: root._display.overrideState
    readonly property string focusLabel: root._display.focusLabel
    readonly property string compactText: root._display.compactText
    readonly property string compactSubtext: root._display.compactSubtext
    readonly property string horizontalText: root._display.horizontalText
    readonly property string tooltipText: root._display.tooltipText
    readonly property string statusReason: root._display.statusReason
    readonly property string ageText: root._display.ageText
    readonly property bool dayRolledOver: root._display.dayRolledOver
    readonly property bool requestInFlight: root._inFlight

    function formatDuration(minutes) {
        return TapasyaLogic.formatDurationLong(minutes)
    }

    function _syncDisplay(nowMs) {
        const ts = nowMs !== undefined ? nowMs : Date.now()
        root._display = TapasyaLogic.deriveDisplayData(root._state, ts)
    }

    function applySettingsText(rawText) {
        const prevEnabled = root.enabled
        const prevEndpoint = root.endpoint
        root.settings = TapasyaLogic.resolveSettings(rawText)
        if (!root.enabled) {
            root._cancelActiveRequest()
            return
        }
        if (!prevEnabled || prevEndpoint !== root.endpoint) {
            root.refresh()
        }
    }

    function _cancelActiveRequest() {
        timeoutTimer.stop()
        root._requestSeq += 1
        const xhr = root._activeXhr
        root._activeXhr = null
        root._inFlight = false
        if (xhr) {
            try {
                xhr.onreadystatechange = null
                xhr.abort()
            } catch (e) {}
        }
    }

    function evaluateNow(nowMs, localDayOverride) {
        const ts = nowMs !== undefined ? nowMs : Date.now()
        const dayStr = localDayOverride || TapasyaLogic.localDayString(new Date(ts))
        root._state = TapasyaLogic.evaluateTick(root._state, ts, dayStr, root.settings)
        root._syncDisplay(ts)
    }

    function handleHttpResult(statusCode, responseText, nowMs, localDayOverride) {
        const ts = nowMs !== undefined ? nowMs : Date.now()
        const dayStr = localDayOverride || TapasyaLogic.localDayString(new Date(ts))
        if (statusCode === 200) {
            root._state = TapasyaLogic.reducePollSuccess(root._state, responseText, ts, dayStr, root.settings)
        } else if (statusCode === 0) {
            root._state = TapasyaLogic.reducePollFailure(root._state, "Daemon offline or unreachable", ts, dayStr, root.settings)
        } else {
            root._state = TapasyaLogic.reducePollFailure(root._state, "HTTP " + statusCode + " from Tapasya", ts, dayStr, root.settings)
        }
        root._syncDisplay(ts)
    }

    function refresh() {
        if (!root.enabled) return
        root.evaluateNow(Date.now())
        if (root._inFlight) return

        const url = TapasyaLogic.normalizeEndpoint(root.endpoint)
        const seq = root._requestSeq + 1
        root._requestSeq = seq
        root._inFlight = true

        let xhr
        try {
            xhr = new XMLHttpRequest()
        } catch (e) {
            root._inFlight = false
            root._state = TapasyaLogic.reducePollFailure(root._state, "HTTP client unavailable", Date.now(), TapasyaLogic.localDayString(new Date()), root.settings)
            root._syncDisplay(Date.now())
            return
        }

        root._activeXhr = xhr
        xhr.onreadystatechange = function() {
            if (seq !== root._requestSeq) return
            if (xhr.readyState !== XMLHttpRequest.DONE) return
            timeoutTimer.stop()
            root._activeXhr = null
            root._inFlight = false
            root.handleHttpResult(xhr.status, String(xhr.responseText || ""), Date.now())
        }

        try {
            xhr.open("GET", url)
            timeoutTimer.restart()
            xhr.send()
        } catch (e) {
            timeoutTimer.stop()
            if (seq === root._requestSeq) {
                root._activeXhr = null
                root._inFlight = false
                root._state = TapasyaLogic.reducePollFailure(root._state, "Daemon connection failed", Date.now(), TapasyaLogic.localDayString(new Date()), root.settings)
                root._syncDisplay(Date.now())
            }
        }
    }

    Timer {
        id: timeoutTimer
        interval: root.requestTimeoutMs
        repeat: false
        onTriggered: {
            if (!root._inFlight) return
            root._cancelActiveRequest()
            const ts = Date.now()
            const dayStr = TapasyaLogic.localDayString(new Date(ts))
            root._state = TapasyaLogic.reducePollFailure(root._state, "Request timed out", ts, dayStr, root.settings)
            root._syncDisplay(ts)
        }
    }

    Timer {
        id: pollTimer
        interval: root.pollIntervalMs
        repeat: true
        running: root.autoPoll && root.enabled
        onTriggered: root.refresh()
    }

    FileView {
        id: settingsFile
        path: root.settingsPath
        watchChanges: true
        printErrors: false
        onLoaded: root.applySettingsText(settingsFile.text())
        onFileChanged: settingsFile.reload()
        onLoadFailed: root.applySettingsText("")
    }

    Component.onCompleted: {
        if (root.autoPoll && root.enabled) {
            root.refresh()
        }
    }

    Component.onDestruction: {
        root._cancelActiveRequest()
    }
}
