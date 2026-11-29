.pragma library

function resolve(backendAvailable, devices, wifiEnabled, wifiDeviceType, preferredInterface) {
    if (!backendAvailable) {
        return {
            available: false,
            enabled: false,
            connected: false,
            ssid: "Unavailable",
            device: "",
            signalStrength: 0,
            connectedDevices: []
        }
    }

    const list = devices || []
    let wifiDevice = null
    let connectedNetwork = null
    const connectedDevices = []
    for (const device of list) {
        if (device.type !== wifiDeviceType) continue
        if (!wifiDevice) wifiDevice = device
        const networks = device.networks ? device.networks.values : []
        for (const network of networks) {
            if (!network.connected) continue
            connectedDevices.push(device.name)
            if (!connectedNetwork || device.name === preferredInterface) {
                wifiDevice = device
                connectedNetwork = network
            }
            break
        }
    }

    if (!wifiDevice) {
        return {
            available: false,
            enabled: false,
            connected: false,
            ssid: "Unavailable",
            device: "",
            signalStrength: 0,
            connectedDevices: []
        }
    }

    return {
        available: true,
        enabled: wifiEnabled,
        connected: connectedNetwork !== null,
        ssid: connectedNetwork
            ? connectedNetwork.name
            : (wifiEnabled ? "Not Connected" : "Wi-Fi Off"),
        device: wifiDevice.name,
        signalStrength: connectedNetwork ? connectedNetwork.signalStrength : 0,
        connectedDevices
    }
}
