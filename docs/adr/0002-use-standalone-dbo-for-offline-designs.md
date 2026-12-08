# Use standalone DBO sessions for Offline Designs

Offline Design tools open an explicit DSN in a short-lived DBO session instead of launching `capture.exe` or routing work through the GUI bridge. Cadence's documented `capture <script>` path still opens Capture, while standalone DBO provides the required no-GUI boundary and lets writes be staged, saved, and verified in a fresh process before publication.

As of 0.1.0-beta.8 that session is the vendored `capture-dsn-cli` SPB 17.4 CLI (`tools\bin\tclsh.exe` and `orDb_Dll_Tcl64.dll`), not this repository's former SPB 16.6 `tcl84` launcher. The 16.6 launcher was removed. Staging, `.DSNlck` handling, fresh-process verification, and atomic publish stay inside capture-dsn-cli.
