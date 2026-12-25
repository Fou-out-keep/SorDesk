; Recommend AI v2.6 — Windows x64 Unified Installer (Inno Setup 6)
; Bundles RustDesk AI Windows Client + Portable Python AI Engine + Auto-Start Task

#ifndef AppVersion
  #define AppVersion "2.6.0"
#endif
#ifndef ClientBuildDir
  #define ClientBuildDir "..\..\rustdesk-ai\flutter\build\windows\x64\runner\Release"
#endif
#ifndef HubBundleDir
  #define HubBundleDir "..\..\build\win_bundle\hub"
#endif

[Setup]
AppId={{8D4F63B2-6C91-4B28-9E15-2026RECOMMENDAI}
AppName=Recommend AI 远程语音控屏
AppVersion={#AppVersion}
AppPublisher=Recommend AI Open Source
DefaultDirName={localappdata}\RecommendAI
DefaultGroupName=Recommend AI
OutputDir=..\..\dist
OutputBaseFilename=recommend-ai-v{#AppVersion}-windows-x64-setup
Compression=lzma2/fast
SolidCompression=yes
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
WizardStyle=modern
DisableProgramGroupPage=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式:"
Name: "autostart"; Description: "开机自动启动 Recommend AI 后台引擎"; GroupDescription: "系统集成:"

[Files]
; 1. RustDesk AI Native Windows Client
Source: "{#ClientBuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; 2. Portable Python + Recommend AI Host Engine
Source: "{#HubBundleDir}\*"; DestDir: "{app}\hub"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Recommend AI"; Filename: "{app}\rustdesk.exe"
Name: "{autodesktop}\Recommend AI"; Filename: "{app}\rustdesk.exe"; Tasks: desktopicon
Name: "{userstartup}\Recommend AI Hub"; Filename: "{app}\hub\python\pythonw.exe"; Parameters: "-m app.run_dual"; WorkingDir: "{app}\hub"; Tasks: autostart

[Run]
Filename: "{app}\hub\python\pythonw.exe"; Parameters: "-m app.run_dual"; WorkingDir: "{app}\hub"; Flags: nowait runhidden
Filename: "{app}\rustdesk.exe"; Description: "立即启动 Recommend AI"; Flags: nowait postinstall skipifsilent
