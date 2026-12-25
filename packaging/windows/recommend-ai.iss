; SorDesk AI v4.0.3 — Windows x64 Unified Installer (Inno Setup 6)
; Bundles SorDesk AI Native Windows Client + RustDesk 1.5.5 FFI & Virtual Display + 100% Pure Rust `sordesk-hub.exe`

#ifndef AppVersion
  #define AppVersion "4.0.3"
#endif
#ifndef ClientBuildDir
  #define ClientBuildDir "..\..\rustdesk-ai\flutter\build\windows\x64\runner\Release"
#endif
#ifndef HubBundleDir
  #define HubBundleDir "..\..\build\win_rust_hub"
#endif

[Setup]
AppId={{8D4F63B2-6C91-4B28-9E15-2026SORDESKAI}
AppName=SorDesk AI
AppVersion={#AppVersion}
AppPublisher=SorDesk AI Open Source
AppPublisherURL=https://github.com/Fou-out-keep/SorDesk
DefaultDirName={localappdata}\SorDeskAI
DefaultGroupName=SorDesk AI
SetupIconFile=..\..\assets\sordesk-ai.ico
OutputDir=..\..\dist
OutputBaseFilename=sordesk-ai-v{#AppVersion}-windows-x64-setup
Compression=lzma2/fast
SolidCompression=yes
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
WizardStyle=modern
DisableProgramGroupPage=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式 (Create Desktop Shortcut)"; GroupDescription: "快捷方式:"
Name: "autostart"; Description: "开机自动启动 SorDesk AI Rust 后台引擎 (Auto-start Rust Hub)"; GroupDescription: "系统集成:"

[Files]
; 1. SorDesk AI Native Windows Client (based on RustDesk 1.5.5, AGPL-3.0) + Virtual Display Drivers
Source: "{#ClientBuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; 2. 100% Native Rust Hub (`sordesk-hub.exe`, playbooks/*.toml, icon)
Source: "{#HubBundleDir}\*"; DestDir: "{app}\hub"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\SorDesk AI"; Filename: "{app}\rustdesk.exe"; IconFilename: "{app}\hub\sordesk-ai.ico"
Name: "{autodesktop}\SorDesk AI"; Filename: "{app}\rustdesk.exe"; IconFilename: "{app}\hub\sordesk-ai.ico"; Tasks: desktopicon
Name: "{userstartup}\SorDesk AI Hub"; Filename: "{app}\hub\sordesk-hub.exe"; WorkingDir: "{app}\hub"; Tasks: autostart

[Run]
Filename: "{app}\hub\sordesk-hub.exe"; WorkingDir: "{app}\hub"; Flags: nowait runhidden
Filename: "{app}\rustdesk.exe"; Description: "立即启动 SorDesk AI (Launch SorDesk AI)"; Flags: nowait postinstall skipifsilent
