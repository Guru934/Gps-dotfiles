import Quickshell
import Quickshell.Services.Notifications

ShellRoot {
    NotificationServer {
        onNotification: notification => console.log("GPS_ISLAND_PRIVATE_NOTIFY", notification.summary)
    }
}
