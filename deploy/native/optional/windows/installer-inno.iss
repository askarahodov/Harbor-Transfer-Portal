; OPTIONAL TEMPLATE - untested. Inno Setup script that wraps an already-built
; portable bundle into a single setup.exe for organisations that want an EXE
; instead of the portable ZIP. This is NOT the primary Windows artifact and is
; not built in CI (no Windows/Wine toolchain on the build host).
;
; Build:
;   1. deploy/native/build-portable.sh --platform windows-x86_64 --skip-runtime \
;        --out dist/native   (provision the Windows runtime + tools on Windows)
;   2. iscc /DBundleDir=dist\native\harbor-transfer-portal-native-windows-x86_64 \
;        installer-inno.iss
;
; Default install location is under the user profile so no admin rights are
; required (matches the "no install" portable intent as closely as an EXE can).

#ifndef BundleDir
  #define BundleDir "..\..\..\..\dist\native\harbor-transfer-portal-native-windows-x86_64"
#endif
#ifndef AppVersion
  #define AppVersion "1.1.4"
#endif

[Setup]
AppName=Harbor Transfer Portal (Native Edition)
AppVersion={#AppVersion}
AppPublisher=Harbor Transfer Portal
DefaultDirName={localappdata}\HarborTransferPortal
DefaultGroupName=Harbor Transfer Portal
PrivilegesRequired=lowest
OutputBaseFilename=harbor-transfer-portal-native-setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName=Harbor Transfer Portal (Native Edition)

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Harbor Transfer Portal"; Filename: "{app}\run.cmd"
Name: "{group}\Uninstall Harbor Transfer Portal"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\run.cmd"; Description: "Start Harbor Transfer Portal"; Flags: postinstall nowait skipifsilent
