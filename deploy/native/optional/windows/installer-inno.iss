; Inno Setup script that wraps an already-built portable bundle into a single
; setup.exe. This is the 2.0.x EXE installer; it is built and smoke-tested in
; .github/workflows/release-native.yml on windows-latest:
;
;   1. Build the Windows portable bundle (runtime + tools provisioned on Windows):
;        deploy/native/build-portable.sh --platform windows-x86_64 \
;          --python-runtime <dir> --download --allow-network --archive zip \
;          --out dist/native
;   2. Compile (version is injected by CI):
;        iscc /DBundleDir=<bundle-dir> /DAppVersion=2.0.1 \
;          /DOutputDir=<out-dir> installer-inno.iss
;
; The installer copies the self-contained bundle (embedded Python, regctl.exe,
; helm.exe, frontend) under the per-user profile so no admin rights are needed.
; It is a convenience wrapper over the same bundle as the portable ZIP; both
; are produced from the identical build.

#ifndef BundleDir
  #define BundleDir "..\..\..\..\dist\native\harbor-transfer-portal-native-windows-x86_64"
#endif
#ifndef AppVersion
  #define AppVersion "2.0.1"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\..\..\dist\native"
#endif

[Setup]
AppName=Harbor Transfer Portal (Native Edition)
AppVersion={#AppVersion}
AppVerName=Harbor Transfer Portal {#AppVersion}
AppPublisher=Harbor Transfer Portal
DefaultDirName={localappdata}\HarborTransferPortal
DefaultGroupName=Harbor Transfer Portal
PrivilegesRequired=lowest
OutputDir={#OutputDir}
OutputBaseFilename=harbor-transfer-portal-native-setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName=Harbor Transfer Portal {#AppVersion} (Native Edition)
DisableProgramGroupPage=yes
; The bundle carries an embedded runtime; do not touch the system Python.
ChangesEnvironment=no

[Files]
; The whole self-contained bundle. `data` is intentionally excluded so user
; data is never overwritten by an (un)install; it is created on first run.
Source: "{#BundleDir}\*"; DestDir: "{app}"; Excludes: "\data\*"; \
  Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Harbor Transfer Portal"; Filename: "{app}\run.cmd"
Name: "{group}\Uninstall Harbor Transfer Portal"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\run.cmd"; Description: "Start Harbor Transfer Portal"; \
  Flags: postinstall nowait skipifsilent
