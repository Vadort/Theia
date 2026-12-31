; Installeur Windows : pour l'utilisateur courant, sans droits d'administrateur.
#ifndef AppVersion
  #error Lancer packaging\windows\build.ps1
#endif

[Setup]
AppId={{6B0E3C1B-7C0D-4B0E-9C55-3D3D5B0F6A21}
AppName=Theia Ingest
AppVersion={#AppVersion}
AppPublisher=Theia
AppPublisherURL=https://github.com/Vadort/Theia
DefaultDirName={autopf}\Theia Ingest
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
LicenseFile=..\..\LICENSE
OutputDir=..\..\dist
OutputBaseFilename=theia-ingest-{#AppVersion}-windows-x64-setup
UninstallDisplayIcon={app}\theia-ingest-agent.exe
CloseApplications=no
WizardStyle=modern

[Languages]
Name: "fr"; MessagesFile: "compiler:Languages\French.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\..\build\pyinstaller\theia-ingest\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{autoprograms}\Theia Ingest"; Filename: "{app}\theia-ingest-agent.exe"; Parameters: "open"

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "Theia Ingest"; ValueData: """{app}\theia-ingest-agent.exe"" serve"; Flags: uninsdeletevalue

[Run]
Filename: "{app}\theia-ingest-agent.exe"; Parameters: "open"; Description: "{cm:LaunchProgram,Theia Ingest}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Code]
// L'agent doit etre arrete pour remplacer ou retirer ses fichiers ; Windows les libere un instant apres sa fin.
// Une copie en cours reprendra au meme fichier apres une mise a jour.
procedure StopAgent;
var
  Code: Integer;
begin
  if Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM theia-ingest-agent.exe', '', SW_HIDE, ewWaitUntilTerminated, Code) and (Code = 0) then
    Sleep(2000);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopAgent;
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    StopAgent;
end;
