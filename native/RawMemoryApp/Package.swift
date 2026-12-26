// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "RawMemoryApp",
    platforms: [
        .macOS(.v14),
    ],
    products: [
        .executable(name: "RawMemoryApp", targets: ["RawMemoryApp"]),
    ],
    targets: [
        .executableTarget(
            name: "RawMemoryApp",
            path: "Sources/RawMemoryApp",
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("CoreGraphics"),
                .linkedFramework("CryptoKit"),
                .linkedFramework("EventKit"),
                .linkedFramework("LocalAuthentication"),
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("Security"),
                .linkedFramework("ServiceManagement"),
                .linkedFramework("Vision"),
                .linkedFramework("WebKit"),
            ]
        ),
        .testTarget(
            name: "RawMemoryAppTests",
            dependencies: ["RawMemoryApp"],
            path: "Tests/RawMemoryAppTests"
        ),
    ]
)
