import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Wayland

Scope {
    FileView {
        path: Quickshell.env("GPS_MAIN_STOP_PATH")
        watchChanges: true
        onFileChanged: reload()
        onLoaded: if (text().trim() === "stop") Qt.quit()
    }

    PanelWindow {
        anchors { left: true; top: true; bottom: true }
        margins { top: 8; bottom: 8 }
        implicitWidth: 57
        exclusiveZone: 57
        color: "transparent"
        WlrLayershell.layer: WlrLayer.Top
        WlrLayershell.namespace: "gps-rail"

        Rectangle {
            x: 4
            y: 4
            width: 12
            height: 12
            color: Quickshell.env("GPS_MAIN_PROFILE_WARM") === "1" ? "#2cc9ed" : "#e422d1"
        }
    }

    Component.onCompleted: console.log("GPS_MAIN_QML_LOADED", Quickshell.processId)
}
