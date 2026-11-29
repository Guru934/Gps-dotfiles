// Guest-only instrumentation for forced name loss and registration barriers.
#include <QCoreApplication>
#include <QDBusConnection>
#include <QFile>
#include <QTimer>

static void installReleaseProbe() {
    const auto path = qEnvironmentVariable("GPS_ISLAND_TEST_RELEASE");
    if (path.isEmpty()) return;
    auto* timer = new QTimer(QCoreApplication::instance());
    QObject::connect(timer, &QTimer::timeout, timer, [timer, path] {
        if (!QFile::exists(path)) return;
        timer->stop();
        auto bus = QDBusConnection::sessionBus();
        const bool released = bus.unregisterService(QStringLiteral("org.freedesktop.Notifications"));
        QFile result(path + QStringLiteral(".result"));
        if (result.open(QIODevice::WriteOnly)) result.write(released ? "released\n" : "failed\n");
    });
    timer->start(25);
}

Q_COREAPP_STARTUP_FUNCTION(installReleaseProbe)

// This interposer is loaded only for an explicitly armed guest race case.
// The gates observe the synchronous Qt call and its actual libdbus send.
#include <QDBusConnectionInterface>
#include <QDBusReply>
#include <dbus/dbus.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <poll.h>
#include <sys/stat.h>
#include <unistd.h>

static void registrationBarrier(const QByteArray& path) {
    if (mkfifo(path.constData(), 0600) != 0) _exit(97);
    const int fd = open(path.constData(), O_RDWR | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) _exit(97);
    QFile ready(QString::fromUtf8(path + ".tmp"));
    if (!ready.open(QIODevice::WriteOnly)) _exit(97);
    ready.write("{\"pid\":" + QByteArray::number(getpid()) + "}\n");
    ready.close();
    if (!ready.rename(QString::fromUtf8(path + ".ready"))) _exit(97);
    struct pollfd event { fd, POLLIN, 0 };
    char byte = 0;
    if (poll(&event, 1, 100000) != 1 || read(fd, &byte, 1) != 1 || byte != '+') _exit(97);
    close(fd);
}

QDBusReply<QDBusConnectionInterface::RegisterServiceReply>
QDBusConnectionInterface::registerService(const QString& service, ServiceQueueOptions queue,
                                          ServiceReplacementOptions replacement) {
    using Register = QDBusReply<RegisterServiceReply> (*)(
        QDBusConnectionInterface*, const QString&, ServiceQueueOptions, ServiceReplacementOptions);
    const auto symbol =
        "_ZN24QDBusConnectionInterface15registerServiceERK7QStringNS_19ServiceQueueOptionsENS_25ServiceReplacementOptionsE";
    const auto real = reinterpret_cast<Register>(dlsym(RTLD_NEXT, symbol));
    if (!real) _exit(97);
    const auto path = qgetenv("GPS_ISLAND_TEST_REGISTRATION");
    const auto stage = qgetenv("GPS_ISLAND_TEST_REGISTRATION_STAGE");
    const bool armed = !path.isEmpty() && service == QStringLiteral("org.freedesktop.Notifications");
    if (armed && stage == "before-registration") registrationBarrier(path);
    auto result = real(this, service, queue, replacement);
    if (armed && stage == "after-registration") registrationBarrier(path);
    return result;
}

extern "C" dbus_bool_t dbus_connection_send_with_reply(
    DBusConnection* connection, DBusMessage* message, DBusPendingCall** pending, int timeout) {
    using Send = decltype(&dbus_connection_send_with_reply);
    const auto real = reinterpret_cast<Send>(dlsym(RTLD_NEXT, "dbus_connection_send_with_reply"));
    if (!real) _exit(97);
    const auto result = real(connection, message, pending, timeout);
    if (!result || qgetenv("GPS_ISLAND_TEST_REGISTRATION_STAGE") != "during-registration"
            || !dbus_message_is_method_call(message, DBUS_INTERFACE_DBUS, "RequestName")) return result;
    DBusMessageIter args;
    if (!dbus_message_iter_init(message, &args)
            || dbus_message_iter_get_arg_type(&args) != DBUS_TYPE_STRING) return result;
    const char* service = nullptr;
    dbus_message_iter_get_basic(&args, &service);
    if (QByteArray(service) == "org.freedesktop.Notifications") {
        dbus_connection_flush(connection);
        registrationBarrier(qgetenv("GPS_ISLAND_TEST_REGISTRATION"));
    }
    return result;
}
