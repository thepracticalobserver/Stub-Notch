from setuptools import setup

APP      = ["upnext.py"]
APP_NAME = "Stub"

OPTIONS = {
    "argv_emulation": False,
    "iconfile": "resources/Stub.icns",
    "plist": {
        "CFBundleName":               APP_NAME,
        "CFBundleDisplayName":        APP_NAME,
        "CFBundleIdentifier":         "com.james.upnext",
        "CFBundleVersion":            "3.10.0",
        "CFBundleShortVersionString": "3.10",
        "NSCalendarsUsageDescription":
            "Stub reads your calendar to show today's meetings.",
        "NSCalendarsFullAccessUsageDescription":
            "Stub reads your calendar to show today's meetings.",
        "NSRemindersUsageDescription":
            "Stub shows your due reminders next to your events.",
        "NSRemindersFullAccessUsageDescription":
            "Stub shows your due reminders next to your events.",
        "NSAppleEventsUsageDescription":
            "Stub opens the Calendar app on the day of the event you click.",
        "NSLocationWhenInUseUsageDescription":
            "Stub uses your location to show the local weather on the lock screen.",
        "NSLocationUsageDescription":
            "Stub uses your location to show the local weather on the lock screen.",
        "NSLocationAlwaysAndWhenInUseUsageDescription":
            "Stub uses your location to show the local weather on the lock screen.",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": "© 2026 James Joice. All rights reserved.",
    },
    "packages": ["EventKit", "Foundation", "AppKit", "WebKit"],
    "includes": [
        "objc",
        "EventKit",
        "Foundation",
        "AppKit",
        "WebKit",
        "CoreFoundation",
    ],
}

setup(
    app=APP,
    name=APP_NAME,
    options={"py2app": OPTIONS},
    setup_requires=["py2app"],
)
