# iOS fixtures

Documented shapes, written by hand (no Mac was rented for them; plan 4 task 15):

- `simctl-devices.json`: `xcrun simctl list devices available -j` as Xcode 26 prints it: an object whose `devices` mapping is keyed by runtime identifier, each value a list of
  devices with `udid`, `name`, `state`, `isAvailable` and `deviceTypeIdentifier` (the `dataPath` and `logPath` of the real output hold the login's home folder and are left out). The UDIDs
  are placeholders of one repeated digit. It holds three iOS runtimes, a watchOS one (never chosen), a booted iPhone (never chosen) and an unavailable one.
- `xcodebuild-showsdks.txt`: `xcodebuild -showsdks`, which lists the simulator SDK as `-sdk iphonesimulator<version>`.

A recording from a real Mac replaces them in task 16 (`references/ios-mac.md`, "Unverified").
