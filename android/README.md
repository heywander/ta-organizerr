# TubeSorter for Android

A small Android app that opens your TubeSorter server full-screen. It has two
screens of its own: one that asks for the server's address, and one that says
the server cannot be reached. Everything else is TubeSorter's own pages,
loaded from your server and laid out for a phone, so every feature of the
server is in the app, and a feature added to the server appears in the app
without an app update.

It needs TubeSorter with the phone layout (the bottom bar with Library,
Health, Recovery and Maintenance). The app does not work without a
connection to the server.

## Build

You need a JDK (17 or newer) and the Android SDK with platform 35 and
build-tools 35.0.0. Point the build at the SDK with `ANDROID_HOME`, or with a
`local.properties` file in this folder containing `sdk.dir=/path/to/Sdk`.

```bash
cd android
./gradlew assembleRelease
```

The app is written to `app/build/outputs/apk/release/app-release.apk`.

Run the checks with:

```bash
./gradlew testDebugUnitTest lintDebug
```

## Install

Copy `app-release.apk` to the phone and open it; Android asks once whether
your file manager may install apps. Or, with the phone connected by USB and
USB debugging on:

```bash
adb install -r app/build/outputs/apk/release/app-release.apk
```

## Connect

On first start the app asks for the server address: what you type in a
browser to open TubeSorter, for example `http://192.168.1.10:8002`. Without
`http://` or `https://` the app tries the encrypted address first and the
plain one second.

- The phone has to reach the server: the same network, or a VPN into it.
- The phone's address has to be allowed by the server's `ALLOWED_IPS`. The
  app says so when the server refuses it.
- A server with a certificate the phone does not trust (self-signed) is
  refused. Use `http://` on your own network, or give the server a
  certificate from a public authority.

Then sign in. **Keep me signed in on this device** is ticked in the app, so
the sign-in lasts `REMEMBER_LIFETIME_DAYS` (30) days after its last use
instead of eight hours.

To move the app to another server, tap the person icon at the top right and
choose **Change server**. The same link is on the sign-in page and on the
"cannot be reached" screen.

## What stays on the phone

- The server address.
- The sign-in cookie the server set, in the app's private storage. It is
  excluded from Android's cloud backup and device-to-device transfer.

The app never stores your password. Links that are not your server's
(YouTube, the Wayback Machine) open in the phone's browser.

## Signing

Android only installs an update over an app that was signed with the same
key. Without further setup the build signs with the debug key that Android's
tools keep in `~/.android/debug.keystore` on the computer that built it. That
is fine for your own phone as long as you keep building on that computer.

To sign with your own key, create a keystore once and describe it in
`android/keystore.properties` (ignored by git, as is any `*.jks`):

```properties
storeFile=release.jks
storePassword=...
keyAlias=tubesorter
keyPassword=...
```

`storeFile` is relative to the `android` folder. Switching keys later means
uninstalling the app once; it then asks for the server address and the
sign-in again.

## How it is put together

| File | What it does |
|---|---|
| `MainActivity` | The web view: only the chosen server's pages load in it, other links go to the browser, an untrusted certificate is never accepted |
| `SetupActivity` | Asks for the address and checks that TubeSorter answers there |
| `ServerAddress` | Turns typed text into a server origin, and tells the server's pages from everything else |
| `ServerCheck` | The check itself: `GET /api/auth/setup-status` |
| `Insets` | Keeps the page clear of the status bar, navigation bar and keyboard |

The pages recognise the app by `TubeSorterApp/<version>` in the user agent
and then show **Change server**, which is a link to
`tubesorter-app://change-server` that the app handles itself.
