import QtQuick
import QtQml.Models

Rectangle {
    id: screen
    width: 1024
    height: 768
    color: "#1b2738"
    focus: true
    property bool announced: false
    property bool pending: false
    property bool expectingFailure: false

    Instantiator {
        id: sessions
        model: sessionModel
        delegate: QtObject {
            required property string file
        }
    }

    function findSession(filename) {
        for (let index = 0; index < sessions.count; ++index) {
            const row = sessions.objectAt(index)
            if (row && row.file.split("/").pop() === filename)
                return index
        }
        return -1
    }

    function login(filename, wrongPassword) {
        if (!announced || pending)
            return
        const index = findSession(filename)
        if (index < 0)
            return
        pending = true
        expectingFailure = wrongPassword
        console.log("GPS_LOGIN_SELECTED", filename, wrongPassword ? "wrong" : "correct")
        sddm.login("fixture", wrongPassword ? "deliberately-invalid" : config.stringValue("FixturePassword"), index)
    }

    Text {
        anchors.centerIn: parent
        color: "white"
        text: "GPS SDDM acceptance\nA   Direct Hyprland via UWSM\nB   Packaged wrapper via UWSM"
        font.pixelSize: 24
    }

    Timer {
        interval: 150
        running: !screen.announced
        repeat: true
        onTriggered: {
            screen.forceActiveFocus()
            if (screen.activeFocus && screen.findSession("gps-direct-uwsm.desktop") >= 0
                    && screen.findSession("hyprland-uwsm.desktop") >= 0) {
                screen.announced = true
                console.log("GPS_GREETER_READY")
            }
        }
    }

    Keys.onPressed: event => {
        if (event.isAutoRepeat)
            return
        switch (event.key) {
        case Qt.Key_A:
            login("gps-direct-uwsm.desktop", false)
            break
        case Qt.Key_B:
            login("hyprland-uwsm.desktop", false)
            break
        case Qt.Key_X:
            login("gps-direct-uwsm.desktop", true)
            break
        default:
            return
        }
        event.accepted = true
    }

    Connections {
        target: sddm
        function onLoginFailed() {
            if (!screen.pending || !screen.expectingFailure)
                return
            screen.pending = false
            screen.expectingFailure = false
            console.log("GPS_LOGIN_REJECTED")
        }
    }
}
