; Inno Setup 6 Installer Script for Qwen4 GPU Operations Console
; Installs per-user under %LOCALAPPDATA%\Programs\Qwen4Console (no UAC needed)
; and keeps all mutable user data under %LOCALAPPDATA%\Qwen4Console so upgrades
; NEVER overwrite user configs, API keys, SSH keys, or logs.

#ifndef MyAppVersion
  #define MyAppVersion "1.1.4"
#endif

#define MyAppName "Qwen4 GPU 算力控制台"
#define MyAppExeName "Qwen4Console.exe"
#define MyAppPublisher "CleoCheng"
#define MyAppURL "https://github.com/CleoCheng/qwen4-colab-console"

[Setup]
AppId={{8F9C3E1D-5A24-4B7A-9C3E-71B4A2D8E601}}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} v{#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={localappdata}\Programs\Qwen4Console
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist\release
OutputBaseFilename=Qwen4Console-Setup-v{#MyAppVersion}
SetupIconFile=app_icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
CloseApplicationsFilter=Qwen4Console.exe
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut (创建桌面快捷方式)"; GroupDescription: "Additional icons:"

[Files]
Source: "..\dist\Qwen4Console\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
  DataDir, KaPidFile, PvPidFile, StopFile, ResumeFile, JsonText: String;
  ResumeKeepalive, ResumeProvision: Boolean;
  KaStr, PvStr: String;
begin
  Result := '';
  DataDir := ExpandConstant('{localappdata}\Qwen4Console');
  KaPidFile := DataDir + '\keepalive\colab_keepalive.pid';
  StopFile := DataDir + '\keepalive\colab_keepalive.STOP';
  PvPidFile := DataDir + '\keepalive\colab_provision.pid';
  ResumeFile := DataDir + '\upgrade_resume.json';

  ResumeKeepalive := FileExists(KaPidFile) and (not FileExists(StopFile));
  ResumeProvision := FileExists(PvPidFile);

  if (ResumeKeepalive or ResumeProvision) and (not FileExists(ResumeFile)) then
  begin
    if ResumeKeepalive then KaStr := 'true' else KaStr := 'false';
    if ResumeProvision then PvStr := 'true' else PvStr := 'false';
    JsonText := '{"keepalive": ' + KaStr + ', "provision": ' + PvStr + '}' + #13#10;
    ForceDirectories(DataDir);
    SaveStringToFile(ResumeFile, JsonText, False);
  end;

  { Briefly pause watchdog task during the ~2s binary replacement so it cannot
    race and re-lock Qwen4Console.exe mid-install; re-enabled in ssPostInstall. }
  Exec(ExpandConstant('{sys}\schtasks.exe'), '/Change /TN Qwen4ColabKeepaliveWatchdog /DISABLE', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);

  { Terminate any running Qwen4Console.exe GUI & headless --worker processes so
    Windows releases all file locks on Qwen4Console.exe and _internal\*.dll.
    Deliberately omits /T so any detached colab.exe keepalive stream stays BUSY! }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM Qwen4Console.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(1200);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    Exec(ExpandConstant('{sys}\schtasks.exe'), '/Change /TN Qwen4ColabKeepaliveWatchdog /ENABLE', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    if WizardSilent() then
    begin
      { Automatically relaunch the upgraded console after silent in-app upgrade. }
      Exec(ExpandConstant('{app}\{#MyAppExeName}'), '', ExpandConstant('{app}'), SW_SHOWNORMAL, ewNoWait, ResultCode);
    end;
  end;
end;
