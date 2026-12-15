import Foundation
import AVFoundation
import CoreMedia

// Use AVExternalStorageDeviceDiscoverySession or AVRouteDetector
// to list AirPlay destinations.
//
// Since AVRouteDetector doesn't expose device names directly,
// we fall back to Bonjour (NetService) browsing for both
// _airplay._tcp and _raop._tcp services.

class AirPlayBrowser: NSObject, NetServiceBrowserDelegate, NetServiceDelegate {
    let browser1 = NetServiceBrowser()
    let browser2 = NetServiceBrowser()
    var services: [NetService] = []
    var resolved: [[String: String]] = []
    var pendingResolves = 0
    let semaphore = DispatchSemaphore(value: 0)

    func discover(timeout: TimeInterval = 4.0) -> [[String: String]] {
        browser1.delegate = self
        browser2.delegate = self
        browser1.searchForServices(ofType: "_airplay._tcp.", inDomain: "local.")
        browser2.searchForServices(ofType: "_raop._tcp.", inDomain: "local.")

        // Run the run loop for discovery
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            RunLoop.current.run(until: Date().addingTimeInterval(0.1))
        }

        browser1.stop()
        browser2.stop()

        // Resolve all found services
        pendingResolves = services.count
        if pendingResolves == 0 { return resolved }

        for service in services {
            service.delegate = self
            service.resolve(withTimeout: 5.0)
        }

        // Wait for all resolves
        let resolveDeadline = Date().addingTimeInterval(6.0)
        while pendingResolves > 0 && Date() < resolveDeadline {
            RunLoop.current.run(until: Date().addingTimeInterval(0.1))
        }

        return resolved
    }

    func netServiceBrowser(_ browser: NetServiceBrowser, didFind service: NetService, moreComing: Bool) {
        // Avoid duplicates
        if !services.contains(where: { $0.name == service.name && $0.type == service.type }) {
            services.append(service)
        }
    }

    func netServiceDidResolveAddress(_ sender: NetService) {
        var info: [String: String] = [
            "name": sender.name,
            "type": sender.type,
            "host": sender.hostName ?? "unknown",
            "port": "\(sender.port)"
        ]

        // Parse TXT record for deviceid (MAC address)
        if let txtData = sender.txtRecordData() {
            let dict = NetService.dictionary(fromTXTRecord: txtData)
            for (key, value) in dict {
                if let str = String(data: value, encoding: .utf8) {
                    if key == "deviceid" || key == "model" || key == "manufacturer" || key == "serialNumber" {
                        info[key] = str
                    }
                }
            }
        }

        resolved.append(info)
        pendingResolves -= 1
    }

    func netService(_ sender: NetService, didNotResolve errorDict: [String: NSNumber]) {
        pendingResolves -= 1
    }
}

// Main
let browser = AirPlayBrowser()
let devices = browser.discover(timeout: 5.0)

// Output as JSON
let uniqueDevices = Dictionary(grouping: devices, by: { $0["name"] ?? "" })
    .compactMapValues { $0.first }

var output: [[String: String]] = []
for (name, info) in uniqueDevices.sorted(by: { $0.key < $1.key }) {
    output.append(info)
}

if let jsonData = try? JSONSerialization.data(withJSONObject: output, options: .prettyPrinted),
   let jsonString = String(data: jsonData, encoding: .utf8) {
    print(jsonString)
} else {
    print("[]")
}
