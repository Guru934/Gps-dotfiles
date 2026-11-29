import QtQuick
import Quickshell
import qs.config

Rectangle {
    id: root

    readonly property string dateTooltip: Qt.formatDate(clock.date, "dddd, dd MMMM yyyy")
    readonly property int digitSize: Math.max(1, Math.min(
        Theme.fontSizeDisplay, Math.floor(width * 0.62),
        Math.floor((height - meter.height - Theme.spacingSm) / 2.65)))
    readonly property color hoursColor: readable(Theme.textMain)
    readonly property color minutesColor: readable(Theme.brandAccent)
    signal tooltipEntered()
    signal tooltipExited()

    radius: Theme.radiusMd
    color: Qt.alpha(Theme.surfaceBase, 0.96)
    border.width: Theme.borderWidth
    border.color: Qt.alpha(Theme.brandAccent, 0.38)

    function luminance(c: color): real {
        const linear = v => v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4)
        return 0.2126 * linear(c.r) + 0.7152 * linear(c.g) + 0.0722 * linear(c.b)
    }

    function contrast(foreground: color, backdrop: real): real {
        const l = luminance(foreground)
        return (Math.max(l, backdrop) + 0.05) / (Math.min(l, backdrop) + 0.05)
    }

    function readable(foreground: color): color {
        // Bound the effect of the wallpaper through the translucent surface.
        const base = root.color
        const a = base.a
        const dark = luminance(Qt.rgba(base.r * a, base.g * a, base.b * a, 1))
        const light = luminance(Qt.rgba(base.r * a + 1 - a, base.g * a + 1 - a, base.b * a + 1 - a, 1))
        const fg = luminance(foreground)
        if ((fg < dark || fg > light) && Math.min(contrast(foreground, dark), contrast(foreground, light)) >= 4.5)
            return foreground
        const againstLight = contrast("white", light)
        const againstDark = contrast("black", dark)
        // Tint the high-contrast endpoint toward the palette whenever possible.
        const endpoint = againstLight >= againstDark ? Qt.rgba(1, 1, 1, 1) : Qt.rgba(0, 0, 0, 1)
        const tint = Qt.tint(endpoint, Qt.alpha(foreground, 0.22))
        return Math.min(contrast(tint, dark), contrast(tint, light)) >= 4.5 ? tint : endpoint
    }

    SystemClock {
        id: clock
        precision: SystemClock.Minutes
    }

    // Static halo geometry. Only the opacity changes during the 5s cycle.
    Item {
        id: glow
        anchors.fill: parent
        opacity: 0.42

        Repeater {
            model: 3
            Rectangle {
                required property int index
                anchors.fill: parent
                anchors.margins: index + 1
                radius: Math.max(0, root.radius - anchors.margins)
                color: "transparent"
                border.width: 1
                border.color: Qt.alpha(Theme.brandAccent, 0.30 / (index + 1))
            }
        }

        SequentialAnimation on opacity {
            running: root.visible && Theme.animDuration > 0
            loops: Animation.Infinite
            NumberAnimation { from: 0.28; to: 0.72; duration: 2500; easing.type: Easing.InOutSine }
            NumberAnimation { from: 0.72; to: 0.28; duration: 2500; easing.type: Easing.InOutSine }
            onRunningChanged: if (!running) glow.opacity = 0.42
        }
    }

    Column {
        anchors.centerIn: parent
        spacing: Math.min(Theme.spacingXs, Math.floor(root.height / 14))

        Text {
            anchors.horizontalCenter: parent.horizontalCenter
            text: String(clock.hours).padStart(2, "0")
            color: root.hoursColor
            font.family: Theme.fontMono
            font.features: ({ "tnum": 1 })
            font.pixelSize: root.digitSize
            font.bold: true
        }

        Rectangle {
            id: meter
            anchors.horizontalCenter: parent.horizontalCenter
            width: Math.round(root.width * 0.54)
            height: Math.max(1, Theme.scaled(2))
            radius: height / 2
            color: Theme.surfaceVariant

            Rectangle {
                width: meter.width * clock.minutes / 60
                height: parent.height
                radius: Math.min(width, height) / 2
                color: root.minutesColor
            }
        }

        Text {
            anchors.horizontalCenter: parent.horizontalCenter
            text: String(clock.minutes).padStart(2, "0")
            color: root.minutesColor
            font.family: Theme.fontMono
            font.features: ({ "tnum": 1 })
            font.pixelSize: root.digitSize
            font.bold: true
        }
    }

    HoverHandler {
        onHoveredChanged: hovered ? root.tooltipEntered() : root.tooltipExited()
    }
}
