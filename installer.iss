; Inno Setup script for iPhone Recent Files.
; Per-user install (no admin/UAC needed) - matches a small personal utility, not
; something that needs to touch Program Files or run for other Windows accounts.
; Build the exe first (PyInstaller --onefile --windowed), then compile this.

#define MyAppName "iPhone Recent Files"
#define MyAppVersion "1.0.1"
#define MyAppPublisher "Berttwm"
#define MyAppURL "https://github.com/Berttwm/iphone-file-viewer"
#define MyAppExeName "iPhone Recent Files.exe"

[Setup]
AppId={{B7F3E4A1-9C2D-4E8B-A5F1-6D8C9E2B4F70}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputBaseFilename=iPhone-Recent-Files-Setup
SetupIconFile=icon.ico
Compression=lzma
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#MyAppExeName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional icons:"; Flags: checkedonce

[Files]
Source: "dist\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent
