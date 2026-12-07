import QtQuick
import qs.config

// Compact read-only Tapasya study-progress pill supporting both vertical
// (LeftRail) and horizontal (bar/pill) orientations.
Rectangle {
    id: root

    property var service: TapasyaStatus
    property int orientation: Qt.Vertical
    property int maxHorizontalWidth: Theme.scaled(230)

    signal clicked()
    signal tooltipEntered(string text, var item)
    signal tooltipExited()

    readonly property bool isHorizontal: root.orientation === Qt.Horizontal
    readonly property bool hovered: pillMouse.containsMouse
    readonly property string availability: root.service ? root.service.availability : "unavailable"
    readonly property bool hasData: root.service ? root.service.hasData === true : false
    readonly property bool isFresh: root.availability === "fresh"
    readonly property bool isStale: root.availability === "stale"
    readonly property bool isUnavailable: root.availability === "unavailable"
    readonly property bool goalCompleted: root.service ? root.service.goalCompleted === true : false
    readonly property bool overrideActive: root.service
        ? (root.service.hasOverrideState === true && root.service.overrideActive === true)
        : false
    readonly property bool focusBadgeActive: root.service
        ? (root.service.hasFocusMode === true && root.service.focusMode !== "" && root.service.focusMode !== "off")
        : false
    readonly property real progress: root.hasData && root.service
        ? Math.max(0, Math.min(1, Number(root.service.progress) || 0))
        : 0
    readonly property string tooltipText: root.service ? (root.service.tooltipText || "") : "Tapasya unavailable"

    readonly property color accentTone: {
        if (root.isUnavailable) return Theme.textMuted
        if (root.isStale || root.overrideActive) return Theme.statusWarn
        if (root.goalCompleted) return Theme.statusGood
        return Theme.brandAccent
    }
    readonly property string studyIcon: {
        if (root.isUnavailable) return "cloud_off"
        if (root.goalCompleted) return "verified"
        return "menu_book"
    }

    readonly property int _hBadgeW: hBadge.visible ? (hBadge.width + Theme.spacingXs) : 0
    readonly property int _hMaxTextW: Math.max(
        Theme.scaled(48),
        root.maxHorizontalWidth - Theme.paddingSm * 2 - iconTextH.implicitWidth - Theme.spacingXs - root._hBadgeW
    )
    readonly property int _hTextW: Math.min(root._hMaxTextW, Math.max(Theme.scaled(48), Math.ceil(hLabel.implicitWidth) + 4))

    implicitWidth: root.isHorizontal
        ? Math.min(root.maxHorizontalWidth, Math.max(Theme.scaled(120), Theme.paddingSm * 2 + iconTextH.implicitWidth + Theme.spacingXs + root._hTextW + root._hBadgeW))
        : Theme.railControlSize
    implicitHeight: root.isHorizontal
        ? Math.max(Theme.controlHeightMd, hContent.implicitHeight + Theme.spacingXs * 2)
        : Math.max(Theme.scaled(52), vContent.implicitHeight + Theme.spacingXs * 2)
    width: implicitWidth
    height: implicitHeight
    clip: true

    radius: root.isHorizontal ? Theme.radiusPill : Theme.radiusSm
    color: root.hovered
        ? Qt.rgba(Theme.cardHover.r, Theme.cardHover.g, Theme.cardHover.b, 0.72)
        : Qt.rgba(Theme.card.r, Theme.card.g, Theme.card.b, 0.45)
    border.width: Theme.borderWidth
    border.color: {
        if (root.hovered) return root.accentTone
        if (root.isStale || root.overrideActive) return Qt.alpha(Theme.statusWarn, 0.65)
        if (root.goalCompleted && root.isFresh) return Qt.alpha(Theme.statusGood, 0.55)
        return Qt.rgba(Theme.border.r, Theme.border.g, Theme.border.b, 0.50)
    }

    scale: pillMouse.pressed ? 0.94 : (root.hovered ? 1.04 : 1.0)
    Behavior on scale {
        enabled: Theme.animationsEnabled && !Theme.reducedMotion
        NumberAnimation { duration: Theme.animFast; easing.type: Theme.easingStandard }
    }
    Behavior on color { ColorAnimation { duration: Theme.animDuration } }
    Behavior on border.color { ColorAnimation { duration: Theme.animDuration } }

    onTooltipTextChanged: {
        if (root.hovered) {
            root.tooltipEntered(root.tooltipText, root)
        }
    }

    // Vertical layout (LeftRail)
    Column {
        id: vContent
        visible: !root.isHorizontal
        anchors.centerIn: parent
        width: parent.width - Theme.spacingXs
        spacing: Math.max(1, Math.round(Theme.spacingXs / 2))

        Item {
            width: parent.width
            height: iconTextV.implicitHeight

            Text {
                id: iconTextV
                anchors.centerIn: parent
                text: root.studyIcon
                color: root.accentTone
                opacity: root.isUnavailable ? 0.65 : 1.0
                font.family: Theme.fontIcon
                font.pixelSize: Theme.scaled(12)
                Behavior on color { ColorAnimation { duration: Theme.animDuration } }
            }

            Rectangle {
                visible: root.isStale || root.overrideActive || root.focusBadgeActive
                width: Math.max(4, Theme.scaled(5))
                height: width
                radius: width / 2
                anchors {
                    top: parent.top
                    right: parent.right
                    rightMargin: 2
                }
                color: (root.isStale || root.overrideActive) ? Theme.statusWarn : Theme.accentSecondary
            }
        }

        Text {
            width: parent.width
            text: root.service ? root.service.compactText : "--"
            color: root.isUnavailable ? Theme.textMuted : Theme.textMain
            font.family: Theme.fontMono
            font.features: ({ "tnum": 1 })
            font.pixelSize: Theme.scaled(8)
            font.bold: true
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
            maximumLineCount: 1
        }

        Rectangle {
            id: vTrack
            width: Math.max(Theme.scaled(18), parent.width - Theme.spacingXs)
            height: Math.max(2, Theme.scaled(3))
            radius: height / 2
            anchors.horizontalCenter: parent.horizontalCenter
            color: Theme.surfaceVariant

            Rectangle {
                width: Math.round(vTrack.width * root.progress)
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

        Text {
            width: parent.width
            text: root.service ? root.service.compactSubtext : "OFF"
            color: root.goalCompleted && root.isFresh ? Theme.statusGood : Theme.textMuted
            font.family: Theme.fontMono
            font.features: ({ "tnum": 1 })
            font.pixelSize: Theme.scaled(7)
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
            maximumLineCount: 1
        }
    }

    // Horizontal layout
    Row {
        id: hContent
        visible: root.isHorizontal
        anchors {
            verticalCenter: parent.verticalCenter
            left: parent.left
            right: parent.right
            leftMargin: Theme.paddingSm
            rightMargin: Theme.paddingSm
        }
        spacing: Theme.spacingXs

        Text {
            id: iconTextH
            anchors.verticalCenter: parent.verticalCenter
            text: root.studyIcon
            color: root.accentTone
            opacity: root.isUnavailable ? 0.65 : 1.0
            font.family: Theme.fontIcon
            font.pixelSize: Theme.iconSm
            Behavior on color { ColorAnimation { duration: Theme.animDuration } }
        }

        Column {
            id: hTextCol
            anchors.verticalCenter: parent.verticalCenter
            width: Math.max(
                Theme.scaled(48),
                hContent.width - iconTextH.width - root._hBadgeW - Theme.spacingXs
            )
            spacing: 2

            Text {
                id: hLabel
                width: parent.width
                text: root.service ? root.service.horizontalText : "Tapasya offline"
                color: root.isUnavailable ? Theme.textMuted : Theme.textMain
                font.family: Theme.fontMono
                font.features: ({ "tnum": 1 })
                font.pixelSize: Theme.fontSizeCaption
                font.bold: true
                elide: Text.ElideRight
                maximumLineCount: 1
            }

            Rectangle {
                id: hTrack
                width: parent.width
                height: Math.max(2, Theme.scaled(3))
                radius: height / 2
                color: Theme.surfaceVariant

                Rectangle {
                    width: Math.round(hTrack.width * root.progress)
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
        }

        Rectangle {
            id: hBadge
            anchors.verticalCenter: parent.verticalCenter
            readonly property string badgeLabel: {
                if (root.isStale) return "STALE"
                if (root.overrideActive) return "OVR"
                if (root.goalCompleted && root.hasData) return "DONE"
                if (root.focusBadgeActive && root.service) return root.service.focusMode.toUpperCase()
                return ""
            }
            visible: badgeLabel !== ""
            width: visible ? Math.min(Theme.scaled(52), hBadgeText.implicitWidth + Theme.spacingSm) : 0
            height: Theme.scaled(16)
            radius: Theme.radiusXs
            color: (root.isStale || root.overrideActive)
                ? Theme.statusWarnBg
                : (root.goalCompleted ? Theme.statusSuccessBg : Theme.surfaceHigh)
            border.width: Theme.borderWidth
            border.color: (root.isStale || root.overrideActive)
                ? Theme.statusWarn
                : (root.goalCompleted ? Theme.statusGood : Theme.outlineSoft)

            Text {
                id: hBadgeText
                anchors.centerIn: parent
                width: Math.min(implicitWidth, parent.width - 4)
                text: hBadge.badgeLabel
                color: (root.isStale || root.overrideActive)
                    ? Theme.statusWarnFg
                    : (root.goalCompleted ? Theme.statusSuccessFg : Theme.textMain)
                font.family: Theme.fontMono
                font.pixelSize: Theme.scaled(7)
                font.bold: true
                horizontalAlignment: Text.AlignHCenter
                elide: Text.ElideRight
            }
        }
    }

    MouseArea {
        id: pillMouse
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onEntered: root.tooltipEntered(root.tooltipText, root)
        onExited: root.tooltipExited()
        onClicked: root.clicked()
    }
}
