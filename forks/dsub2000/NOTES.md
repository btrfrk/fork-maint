# dsub2000

- Upstream's default branch is `edge`; `master` is old. The fork branch is
  `working`.
- The first commit of the stack sets the fork's application ID
  (`deploy.app_id`) and the versionCode from the `buildNumber` Gradle
  property. Keep it first. At a conflict in `app/build.gradle`, take
  upstream's `versionCode` and `versionName` lines and put the
  `buildNumber` expression back with upstream's code as the fallback.
- `namespace` stays `github.paroj.dsub2000`: only the application ID
  changes, so the Java packages and `R` class are upstream's.
- The build is the `floss` flavor. `google` adds Chromecast through Play
  services and is not built.
- Upstream has no unit tests; its tests are instrumented and need an
  emulator. `box.verify` only compiles them.
- If upstream raises `compileSdkVersion` or the Android Gradle plugin's
  default build-tools, the flake's `platformVersions` and
  `buildToolsVersion` need the same. Report it and stop. Don't change the
  flake during a run.
- Signing: the box builds with a throwaway key, the host re-signs with
  `apksigner` and checks that the only signer is `deploy.cert_sha256`.
