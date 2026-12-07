import Quickshell
import Quickshell.Wayland
import QtQuick
import qs.config

// Read-only Tapasya study detail popup docked right of the Left Rail,
// matching WifiPopup / BluetoothPopup / BatteryPopup / TrayPopup conventions.
PanelWindow {
    id: root

    property var hub: null
    property var service: TapasyaStatus

    readonly property bool isOpen: root.hub
        ? (root.hub.dashboardOpen && root.hub.activePopup === "tapasya")
        : false
    readonly property var targetScreen: (root.hub && root.hub.popupScreen)
        ? root.hub.popupScreen
        : (Quickshell.screens.length > 0 ? Quickshell.screens[0] : null)

    readonly property string availability: root.service ? root.service.availability : "unavailable"
    readonly property bool hasData: root.service ? root.service.hasData === true : false
    readonly property bool isFresh: root.availability === "fresh"
    readonly property bool isStale: root.availability === "stale"
    readonly property bool isUnavailable: root.availability === "unavailable"
    readonly property bool goalCompleted: root.service ? root.service.goalCompleted === true : false
    readonly property bool hasGoal: root.service ? root.service.hasGoal === true : false
    readonly property real progress: root.hasData && root.service
        ? Math.max(0, Math.min(1, Number(root.service.progress) || 0))
        : 0

    readonly property color accentTone: {
        if (root.isUnavailable) return Theme.textMuted
        if (root.isStale) return Theme.statusWarn
        if (root.goalCompleted) return Theme.statusGood
        return Theme.brandAccent
    }

    function fmt(minutes) {
        if (!root.service || typeof root.service.formatDuration !== "function") return "Unavailable"
        return root.service.formatDuration(minutes)
    }

    function close() {
        hideTimer.stop()
        if (root.hub) root.hub.closePopup()
    }

    property bool hasEnteredPopup: false

    onIsOpenChanged: {
        if (root.isOpen) {
            root.hasEnteredPopup = false
            hideTimer.stop()
            if (root.service && typeof root.service.refresh === "function") {
                root.service.refresh()
            }
        } else {
            hideTimer.stop()
        }
    }

    screen: root.targetScreen
    anchors { top: true; left: true }
    margins {
        left: Theme.sidebarRailWidth + Theme.spacingSm
        top: {
            const h = root.height > 0 ? root.height : Theme.scaled(280)
            const sh = root.targetScreen ? root.targetScreen.height : 900
            const ay = (root.hub && root.hub.popupAnchorY >= 0) ? root.hub.popupAnchorY : Math.round(sh / 2)
            return Math.max(8, Math.min(Math.max(8, sh - h - 8), ay - h / 2))
        }
    }
    implicitWidth: Theme.systemPopupWidth
    implicitHeight: Math.min(Theme.scaled(430), Math.max(Theme.scaled(190), mainCol.implicitHeight + Theme.paddingMd * 2))
    color: "transparent"
    visible: root.isOpen
    exclusionMode: ExclusionMode.Ignore
    WlrLayershell.layer: WlrLayer.Overlay
    WlrLayershell.namespace: "gps-tapasya-popup"
    WlrLayershell.keyboardFocus: root.isOpen ? WlrKeyboardFocus.OnDemand : WlrKeyboardFocus.None

    Shortcut {
        sequence: "Escape"
        context: Qt.ApplicationShortcut
        enabled: root.isOpen
        onActivated: root.close()
    }

    Timer {
        id: hideTimer
        interval: 350
        repeat: false
        onTriggered: {
            if (!popupHover.hovered) root.close()
        }
    }

    component DetailRow: Item {
        property string label: ""
        property string value: ""
        property color valueColor: Theme.textMain
        width: parent.width
        height: Math.max(Theme.scaled(20), valueLabel.implicitHeight + 2)

        Text {
            id: keyLabel
            anchors {
                left: parent.left
                verticalCenter: parent.verticalCenter
            }
            text: parent.label
            color: Theme.textDim
            font.family: Theme.fontUi
            font.pixelSize: Theme.fontSizeCaption
        }

        Text {
            id: valueLabel
            anchors {
                right: parent.right
                left: keyLabel.right
                leftMargin: Theme.spacingSm
                verticalCenter: parent.verticalCenter
            }
            text: parent.value
            color: parent.valueColor
            font.family: Theme.fontMono
            font.pixelSize: Theme.fontSizeCaption
            font.bold: true
            horizontalAlignment: Text.AlignRight
            elide: Text.ElideRight
        }
    }

    Rectangle {
        anchors.fill: parent
        radius: Theme.radiusPanel
        color: Theme.surface
        border.width: Theme.borderWidth
        border.color: root.isStale ? Theme.statusWarn : (root.goalCompleted && root.isFresh ? Theme.statusGood : Theme.brandAccent)

        HoverHandler {
            id: popupHover
            onHoveredChanged: {
                if (hovered) {
                    root.hasEnteredPopup = true
                    hideTimer.stop()
                } else if (root.hasEnteredPopup) {
                    hideTimer.restart()
                }
            }
        }

        Column {
            id: mainCol
            anchors {
                top: parent.top
                left: parent.left
                right: parent.right
                margins: Theme.paddingMd
            }
            spacing: Theme.spacingSm

            // Header
            Item {
                width: parent.width
                height: Theme.scaled(26)

                Row {
                    anchors {
                        left: parent.left
                        verticalCenter: parent.verticalCenter
                    }
                    spacing: Theme.spacingXs

                    Text {
                        anchors.verticalCenter: parent.verticalCenter
                        text: root.isUnavailable ? "cloud_off" : (root.goalCompleted ? "verified" : "menu_book")
                        color: root.accentTone
                        font.family: Theme.fontIcon
                        font.pixelSize: Theme.iconSm
                    }

                    Text {
                        anchors.verticalCenter: parent.verticalCenter
                        text: "TAPASYA STUDY"
                        color: Theme.textMain
                        font.family: Theme.fontUi
                        font.pixelSize: Theme.fontSizeSubheading
                        font.bold: true
                    }
                }

                Row {
                    anchors {
                        right: parent.right
                        verticalCenter: parent.verticalCenter
                    }
                    spacing: Theme.spacingXs

                    Rectangle {
                        height: Theme.scaled(22)
                        width: Math.min(Theme.scaled(120), statusPillText.implicitWidth + Theme.spacingMd)
                        radius: height / 2
                        color: root.isFresh
                            ? Theme.statusSuccessBg
                            : (root.isStale ? Theme.statusWarnBg : Theme.statusDangerBg)
                        border.width: Theme.borderWidth
                        border.color: root.isFresh
                            ? Theme.statusGood
                            : (root.isStale ? Theme.statusWarn : Theme.statusDangerBorder)

                        Text {
                            id: statusPillText
                            anchors.centerIn: parent
                            width: Math.min(implicitWidth, parent.width - Theme.spacingXs)
                            text: root.service ? root.service.availabilityLabel.toUpperCase() : "OFFLINE"
                            color: root.isFresh
                                ? Theme.statusSuccessFg
                                : (root.isStale ? Theme.statusWarnFg : Theme.statusDangerFg)
                            font.family: Theme.fontMono
                            font.pixelSize: Theme.fontSizeSmall
                            font.bold: true
                            horizontalAlignment: Text.AlignHCenter
                            elide: Text.ElideRight
                        }
                    }

                    Rectangle {
                        width: Theme.scaled(26)
                        height: Theme.scaled(26)
                        radius: width / 2
                        color: closeMouse.containsMouse ? Theme.cardHover : Theme.card

                        Text {
                            anchors.centerIn: parent
                            text: "✕"
                            color: Theme.textMuted
                            font.pixelSize: Theme.fontSizeCaption
                        }

                        MouseArea {
                            id: closeMouse
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: root.close()
                        }
                    }
                }
            }

            // Progress summary card
            Rectangle {
                width: parent.width
                height: summaryCol.implicitHeight + Theme.paddingMd * 2
                radius: Theme.radiusCard
                color: Theme.card
                border.width: Theme.borderWidth
                border.color: Theme.outlineSoft

                Column {
                    id: summaryCol
                    anchors {
                        top: parent.top
                        left: parent.left
                        right: parent.right
                        margins: Theme.paddingMd
                    }
                    spacing: Theme.spacingXs

                    Item {
                        width: parent.width
                        height: studiedHeadline.implicitHeight

                        Text {
                            id: studiedHeadline
                            anchors {
                                left: parent.left
                                right: pctHeadline.left
                                rightMargin: Theme.spacingSm
                                verticalCenter: parent.verticalCenter
                            }
                            text: {
                                if (!root.hasData) return "Unavailable"
                                if (!root.hasGoal) return root.fmt(root.service.studiedMinutes)
                                return root.fmt(root.service.studiedMinutes) + " / " + root.fmt(root.service.goalMinutes)
                            }
                            color: root.hasData ? Theme.textMain : Theme.textMuted
                            font.family: Theme.fontMono
                            font.features: ({ "tnum": 1 })
                            font.pixelSize: Theme.fontSizeHeading
                            font.bold: true
                            elide: Text.ElideRight
                        }

                        Text {
                            id: pctHeadline
                            anchors {
                                right: parent.right
                                verticalCenter: parent.verticalCenter
                            }
                            text: {
                                if (!root.hasData || !root.hasGoal || root.service.completionPercent === null) return "—"
                                return root.service.completionPercent + "%"
                            }
                            color: root.accentTone
                            font.family: Theme.fontMono
                            font.features: ({ "tnum": 1 })
                            font.pixelSize: Theme.fontSizeSubheading
                            font.bold: true
                        }
                    }

                    Rectangle {
                        id: progressTrack
                        width: parent.width
                        height: Theme.scaled(6)
                        radius: height / 2
                        color: Theme.track

                        Rectangle {
                            width: Math.round(progressTrack.width * root.progress)
                            height: parent.height
                            radius: parent.radius
                            color: root.accentTone
                            visible: root.hasData && width > 0
                            Behavior on width {
                                enabled: Theme.animationsEnabled && !Theme.reducedMotion
                                NumberAnimation { duration: Theme.animNormal; easing.type: Theme.easingStandard }
                            }
                            Behavior on color { ColorAnimation { duration: Theme.animDuration } }
                        }
                    }

                    Item {
                        width: parent.width
                        height: dayText.implicitHeight

                        Text {
                            id: dayText
                            anchors {
                                left: parent.left
                                verticalCenter: parent.verticalCenter
                            }
                            text: root.hasData && root.service.day
                                ? ("Day · " + root.service.day)
                                : (root.service ? root.service.statusReason : "Daemon offline")
                            color: Theme.textDim
                            font.family: Theme.fontUi
                            font.pixelSize: Theme.fontSizeCaption
                            elide: Text.ElideRight
                            width: parent.width - remHint.width - Theme.spacingSm
                        }

                        Text {
                            id: remHint
                            anchors {
                                right: parent.right
                                verticalCenter: parent.verticalCenter
                            }
                            text: {
                                if (!root.hasData) return ""
                                if (!root.hasGoal) return "No goal"
                                if (root.goalCompleted) {
                                    return root.service.overshootMinutes > 0
                                        ? ("+" + root.fmt(root.service.overshootMinutes) + " over")
                                        : "Goal met"
                                }
                                return root.fmt(root.service.remainingMinutes) + " left"
                            }
                            color: root.goalCompleted ? Theme.statusGood : Theme.textMuted
                            font.family: Theme.fontMono
                            font.pixelSize: Theme.fontSizeCaption
                        }
                    }
                }
            }

            // Read-only detail breakdown
            Column {
                width: parent.width
                spacing: Theme.spacingXs

                DetailRow {
                    label: "Studied today"
                    value: root.hasData ? root.fmt(root.service.studiedMinutes) : "Unavailable"
                    valueColor: root.hasData ? Theme.textMain : Theme.textMuted
                }

                DetailRow {
                    label: "Daily goal"
                    value: !root.hasData ? "Unavailable" : (root.hasGoal ? root.fmt(root.service.goalMinutes) : "Not set")
                    valueColor: root.hasData && root.hasGoal ? Theme.textMain : Theme.textMuted
                }

                DetailRow {
                    label: "Remaining"
                    value: {
                        if (!root.hasData) return "Unavailable"
                        if (!root.hasGoal) return "No daily goal"
                        if (root.goalCompleted) return "0 min (Completed)"
                        return root.fmt(root.service.remainingMinutes)
                    }
                    valueColor: !root.hasData ? Theme.textMuted : (root.goalCompleted ? Theme.statusGood : Theme.textMain)
                }

                DetailRow {
                    label: "Completion"
                    value: (root.hasData && root.hasGoal && root.service.completionPercent !== null)
                        ? (root.service.completionPercent + "%")
                        : "—"
                    valueColor: (root.hasData && root.hasGoal) ? root.accentTone : Theme.textMuted
                }

                DetailRow {
                    label: "Focus mode"
                    value: root.hasData && root.service ? root.service.focusLabel : "Unavailable"
                    valueColor: (root.hasData && root.service && (root.service.hasFocusMode || root.service.hasLockedState || root.service.hasOverrideState))
                        ? (root.service.overrideActive ? Theme.statusWarn : Theme.textMain)
                        : Theme.textMuted
                }

                DetailRow {
                    label: "Service"
                    value: root.service ? (root.service.availabilityLabel + (root.service.statusReason && !root.isFresh ? " · " + root.service.statusReason : "")) : "Unavailable"
                    valueColor: root.isFresh ? Theme.statusGood : (root.isStale ? Theme.statusWarn : Theme.textMuted)
                }
            }
        }
    }
}
