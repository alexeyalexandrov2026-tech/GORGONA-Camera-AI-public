; GORGONA — Inno Setup installer (per-user, no administrator rights required).
; Build with scripts\build_installer.ps1 (it stages a clean tree into build\stage first).

#define MyAppName "Gorgona One Cherubim"
#ifndef MyAppVersion
  #define MyAppVersion "1.2.10"
#endif
#define MyAppPublisher "Gorgona One Cherubim"
#define MyAppExe "runtime\pythonw.exe"

#ifndef StageDir
  #define StageDir "..\build\stage"
#endif
#ifndef RcTestMode
  #define RcTestMode 0
#endif
#ifndef LifecycleTestMode
  #define LifecycleTestMode 0
#endif
#if (Int(RcTestMode) != 0 && Int(RcTestMode) != 1) || (Int(LifecycleTestMode) != 0 && Int(LifecycleTestMode) != 1)
  #error Invalid installer test mode
#endif
#if Int(RcTestMode) && Int(LifecycleTestMode)
  #error Test modes are mutually exclusive
#endif

#if Int(RcTestMode)
  #define ShortcutSuffix " RC Test"
#elif Int(LifecycleTestMode)
  #define ShortcutSuffix " Release Validation"
#else
  #define ShortcutSuffix ""
#endif

[Setup]
#if Int(RcTestMode)
AppId={{A76CDB7F-3A12-40C8-9E0E-864ED4F1A132}
AppName={#MyAppName} RC Test
#elif Int(LifecycleTestMode)
; Only identity changes: [Tasks], [Run], and lifecycle match the release build.
AppId={{AF67466D-96F7-4EC0-9BC0-71280594D390}
AppName={#MyAppName} Release Validation
#else
AppId={{7C4F2E19-9B3D-4A61-9C2E-1A2B3C4D5E6F}
AppName={#MyAppName}
#endif
AppVersion={#MyAppVersion}
SetupLogging=yes
SetupMutex=GORGONA.CameraMonitor.Setup{#ShortcutSuffix}
AppPublisher={#MyAppPublisher}
AppVerName={#MyAppName} {#MyAppVersion}
; Per-user install: works without admin (the target machine's user is non-elevated).
PrivilegesRequired=lowest
#ifdef CommercialSigning
  #if Int(RcTestMode) || Int(LifecycleTestMode)
    #error Commercial signing is incompatible with validation mode
  #endif
SignTool=GorgonaRelease
SignedUninstaller=yes
#elif !Int(RcTestMode) && !Int(LifecycleTestMode)
  #error Commercial builds require the signing configuration in build_installer.ps1
#endif
CloseApplications=yes
RestartApplications=no
#if Int(RcTestMode)
DefaultDirName={localappdata}\Programs\GORGONA-RC-Test
#elif Int(LifecycleTestMode)
DefaultDirName={localappdata}\Programs\GORGONA-Release-Validation
#else
DefaultDirName={localappdata}\Programs\GORGONA
#endif
DisableProgramGroupPage=yes
#if Int(RcTestMode)
DefaultGroupName={#MyAppName} RC Test
#elif Int(LifecycleTestMode)
DefaultGroupName={#MyAppName} Release Validation
#else
DefaultGroupName={#MyAppName}
#endif
OutputDir=Output
#if Int(RcTestMode)
OutputBaseFilename=GORGONA-RC-Test-{#MyAppVersion}
#elif Int(LifecycleTestMode)
OutputBaseFilename=GORGONA-Lifecycle-Test-{#MyAppVersion}
#else
OutputBaseFilename=GORGONA-Setup-{#MyAppVersion}
#endif
Compression=lzma2/max
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
LicenseFile={#StageDir}\LICENSE
UninstallDisplayName={#MyAppName} Camera Monitor{#ShortcutSuffix}
UninstallDisplayIcon={app}\desktop\GORGONA Desktop.exe
; Recordings/evidence can be large; make the requirement explicit.
; Updates temporarily retain the previous binaries while installing a clean tree.
ExtraDiskSpaceRequired=2147483648

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
#if Int(RcTestMode)
#else
Name: "autostart"; Description: "Start GORGONA automatically when I log on (24/7 monitoring)"; GroupDescription: "Startup"
#endif
Name: "desktopicon"; Description: "Create Desktop shortcuts to GORGONA and its browser dashboard"; GroupDescription: "Shortcuts"; Flags: unchecked

[Files]
; Extracted before replacing any runtime file. This script validates the exact
; install root and asks its own guardian/worker for a clean shutdown.
Source: "{#StageDir}\src\gorgona\service\lifecycle.py"; DestDir: "{tmp}"; \
  DestName: "gorgona-install-lifecycle.py"; Flags: dontcopy
; Everything except the top-level config/ (handled below so user settings & secrets survive
; upgrades). NOTE the LEADING BACKSLASH: it anchors the pattern to the source root. Without it
; Inno matches "config\*" at any depth and silently strips src\gorgona\config\* too, which
; installs a broken package (ModuleNotFoundError: gorgona.config.loader).
Source: "{#StageDir}\*"; DestDir: "{app}"; Excludes: "\config\*"; \
  Flags: recursesubdirs createallsubdirs ignoreversion
; Default config only if the user does not already have one.
Source: "{#StageDir}\config\gorgona.yaml"; DestDir: "{app}\config"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "{#StageDir}\config\gorgona.demo.yaml"; DestDir: "{app}\config"; Flags: ignoreversion
Source: "{#StageDir}\config\.env.example"; DestDir: "{app}\config"; Flags: ignoreversion
; Seed .env from the example on a fresh install; never overwrite an existing one (holds secrets).
Source: "{#StageDir}\config\.env.example"; DestDir: "{app}\config"; DestName: ".env"; \
  Flags: onlyifdoesntexist uninsneveruninstall

[Icons]
Name: "{group}\GORGONA Camera Monitor"; Filename: "{app}\desktop\GORGONA Desktop.exe"; WorkingDir: "{app}"
Name: "{group}\GORGONA Dashboard"; Filename: "{app}\runtime\pythonw.exe"; Parameters: "-I ""{app}\scripts\run_console.py"" open-dashboard"; WorkingDir: "{app}"
Name: "{group}\Start GORGONA (background)"; Filename: "{app}\runtime\pythonw.exe"; \
  Parameters: """{app}\scripts\run_service.py"""; WorkingDir: "{app}"; AppUserModelID: "GORGONA.CameraMonitor"
Name: "{group}\GORGONA Console"; Filename: "{app}\runtime\python.exe"; \
  Parameters: """{app}\scripts\run_console.py"""; WorkingDir: "{app}"
Name: "{group}\Edit configuration"; Filename: "notepad.exe"; Parameters: """{app}\config\gorgona.yaml"""
Name: "{group}\Uninstall GORGONA"; Filename: "{uninstallexe}"
Name: "{autodesktop}\GORGONA Camera Monitor{#ShortcutSuffix}"; Filename: "{app}\desktop\GORGONA Desktop.exe"; Tasks: desktopicon
Name: "{autodesktop}\GORGONA Dashboard{#ShortcutSuffix}"; Filename: "{app}\runtime\pythonw.exe"; Parameters: "-I ""{app}\scripts\run_console.py"" open-dashboard"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
#if Int(RcTestMode)
#else
; Optional per-user logon task (reuses the tested CLI implementation).
Filename: "{app}\runtime\python.exe"; Parameters: """{app}\scripts\run_console.py"" install-autostart"; \
  WorkingDir: "{app}"; Tasks: autostart; Flags: runhidden waituntilterminated
; Offer to start monitoring immediately.
Filename: "{app}\runtime\pythonw.exe"; Parameters: """{app}\scripts\run_service.py"""; \
  WorkingDir: "{app}"; Description: "Start monitoring now"; Flags: nowait postinstall skipifsilent; Check: CanLaunch
#endif
; Open the independent window; the browser dashboard remains a recovery shortcut.
Filename: "{app}\desktop\GORGONA Desktop.exe"; Description: "Open GORGONA"; \
  Flags: postinstall skipifsilent shellexec nowait; Check: CanLaunch

[UninstallDelete]
Type: files; Name: "{app}\GORGONA Dashboard.url"
Type: filesandordirs; Name: "{app}\src\__pycache__"
; NOTE: {app}\data (events, clips, database) and {app}\config are deliberately NOT deleted,
; so evidence and settings survive an uninstall. Remove them by hand if you want a clean wipe.

[Messages]
WelcomeLabel2=This will install [name/ver] — a local 24/7 AI camera monitor.%n%nCamera analysis runs on this machine. Remote access and cloud archival are optional and must be configured separately.

[Code]
const
  LastManaged = 14;
var
  QuiescedBySetup: Boolean;
  BinaryBackupCreated: Boolean;
  BinaryBackupComplete: Boolean;
  Preserved: array[0..LastManaged] of Boolean;
  RestartAttempted: Boolean;
  SavedInventory: array[0..LastManaged] of String;
  Moved: array[0..LastManaged] of Boolean;
  UpdatePage: TOutputMarqueeProgressWizardPage;
  ShowingUpdate: Boolean;
  UpdateStage: String;
  CheckedFiles: Integer;

procedure InitializeWizard;
begin
  UpdatePage := CreateOutputMarqueeProgressPage('Updating GORGONA',
    'Please keep Setup open. Checking program files can take several minutes.');
end;

procedure ReportStage(Stage: String);
begin
  Log('GORGONA update: ' + Stage);
  UpdateStage := Stage;
  CheckedFiles := 0;
  if ShowingUpdate then begin
    UpdatePage.SetText(Stage, '');
    UpdatePage.Animate;
  end;
end;

procedure ShowUpdate;
begin
  if WizardSilent then Exit;
  UpdatePage.Show;
  ShowingUpdate := True;
end;

procedure HideUpdate;
begin
  if not ShowingUpdate then Exit;
  ShowingUpdate := False;
  UpdatePage.Hide;
end;

procedure FileChecked;
begin
  // Animate pumps the wizard message queue while Pascal Script walks the tree.
  // Never access the page during silent setup or after the wizard closes.
  if not ShowingUpdate then Exit;
  CheckedFiles := CheckedFiles + 1;
  if (CheckedFiles = 1) or ((CheckedFiles mod 16) = 0) then begin
    UpdatePage.SetText(UpdateStage, 'Files checked: ' + IntToStr(CheckedFiles));
    UpdatePage.Animate;
  end;
end;

function BackupPath: String;
begin
  Result := ExpandConstant('{app}\.gorgona-install-backup');
end;

function ManagedEntry(Index: Integer): String;
begin
  case Index of
    0: Result := 'runtime';
    1: Result := 'src';
    2: Result := 'scripts';
    3: Result := 'desktop';
    4: Result := 'models';
    5: Result := 'third_party';
    6: Result := 'requirements.txt';
    7: Result := 'requirements-runtime.lock';
    8: Result := 'pyproject.toml';
    9: Result := 'source';
    10: Result := 'LICENSE';
    11: Result := 'THIRD_PARTY_NOTICES.md';
    12: Result := 'docs\QUICKSTART.md';
    13: Result := 'config\.env.example';
    14: Result := 'config\gorgona.demo.yaml';
  end;
end;

// Include nested files and empty folders. Never follow a junction into user data.
procedure InventoryEntry(Base, Rel: String; Entries: TStringList);
var
  Found: TFindRec;
  Item: String;
begin
  Item := Base + '\' + Rel;
  if not FindFirst(Item, Found) then RaiseException('Unreadable program path');
  try
    if (Found.Attributes and $400) <> 0 then RaiseException('Linked program path');
  finally
    FindClose(Found);
  end;
  if not DirExists(Item) then begin
    Entries.Add(GetSHA256OfFile(Item) + ' ' + Rel);
    FileChecked;
    Exit;
  end;
  Entries.Add('directory ' + Rel);
  if not FindFirst(Item + '\*', Found) then RaiseException('Unreadable program folder');
  try
    repeat
      if (Found.Name <> '.') and (Found.Name <> '..') then
        InventoryEntry(Base, Rel + '\' + Found.Name, Entries);
    until not FindNext(Found);
  finally
    FindClose(Found);
  end;
end;

function Inventory(Base: String; Index: Integer): String;
var
  Entries: TStringList;
begin
  Result := '';
  Entries := TStringList.Create;
  try
    try
      InventoryEntry(Base, ManagedEntry(Index), Entries);
      Entries.Sort;
      Result := Entries.Text;
    except
      Log('Cannot verify program files: ' + ManagedEntry(Index));
    end;
  finally
    Entries.Free;
  end;
end;

function MovedFilesIntact: Boolean;
var
  Index: Integer;
begin
  Result := False;
  for Index := 0 to LastManaged do
    if Moved[Index] and (SavedInventory[Index] <> Inventory(BackupPath, Index)) then Exit;
  Result := True;
end;

function BackupIntact: Boolean;
var
  Index: Integer;
  Saved: String;
begin
  Result := False;
  if not FileExists(BackupPath + '\runtime\python.exe') then Exit;
  for Index := 0 to LastManaged do begin
    Saved := BackupPath + '\' + ManagedEntry(Index);
    if Preserved[Index] <> (DirExists(Saved) or FileExists(Saved)) then Exit;
  end;
  Result := MovedFilesIntact;
end;

function SafeParent(Path: String): Boolean;
var
  Found: TFindRec;
begin
  Result := False;
  if not FindFirst(ExtractFileDir(Path), Found) then Exit;
  try
    Result := ((Found.Attributes and $400) = 0) and ((Found.Attributes and $10) <> 0);
  finally
    FindClose(Found);
  end;
end;

function BackupBinaries: Boolean;
var
  Index: Integer;
  Source, Destination: String;
begin
  Result := False;
  if DirExists(BackupPath) then Exit;
  if not CreateDir(BackupPath) then Exit;
  BinaryBackupCreated := True;
  ReportStage('Saving the previous version for recovery');
  for Index := 0 to LastManaged do begin
    Source := ExpandConstant('{app}\') + ManagedEntry(Index);
    Destination := BackupPath + '\' + ManagedEntry(Index);
    if Index >= 12 then begin
      // Only replace shipped files, never the surrounding user directories.
      if DirExists(ExtractFileDir(Source)) and not SafeParent(Source) then Exit;
      if DirExists(Source) then Exit;
      if not ForceDirectories(ExtractFileDir(Destination)) or not SafeParent(Destination) then Exit;
    end;
    Preserved[Index] := DirExists(Source) or FileExists(Source);
    if Preserved[Index] then begin
      SavedInventory[Index] := Inventory(ExpandConstant('{app}'), Index);
      if SavedInventory[Index] = '' then Exit;
    end;
    if Preserved[Index] and not RenameFile(Source, Destination) then begin
      Log('Could not preserve owned binaries: ' + ManagedEntry(Index));
      Exit;
    end;
    Moved[Index] := Preserved[Index];
  end;
  ReportStage('Verifying the recovery copy');
  BinaryBackupComplete := BackupIntact;
  Result := BinaryBackupComplete;
end;

function RestoreBinaries: Boolean;
var
  Index: Integer;
  Source, Destination: String;
begin
  Result := False;
  ReportStage('Checking files before restoring the previous version');
  if not MovedFilesIntact then Exit;
  Result := True;
  for Index := 0 to LastManaged do begin
    Source := BackupPath + '\' + ManagedEntry(Index);
    Destination := ExpandConstant('{app}\') + ManagedEntry(Index);
    if Moved[Index] and (Index >= 12) then begin
      // Never remove a nonempty directory or follow a link at a file target.
      if not ForceDirectories(ExtractFileDir(Destination)) or not SafeParent(Destination) or
         not SafeParent(Source) or DirExists(Source) then
        Result := False
      else if not BinaryBackupComplete and (FileExists(Destination) or DirExists(Destination)) then
        Result := False
      else if DirExists(Destination) and not RemoveDir(Destination) then
        Result := False
      else if FileExists(Destination) and not DeleteFile(Destination) then
        Result := False
      else if not RenameFile(Source, Destination) then
        Result := False
      else Moved[Index] := False;
    end else if Moved[Index] then begin
      if (DirExists(Destination) or FileExists(Destination)) and
         ((not BinaryBackupComplete) or not DelTree(Destination, True, True, True)) then begin
        Result := False;
        Log('Could not remove incomplete owned binaries: ' + ManagedEntry(Index));
      end else if not RenameFile(Source, Destination) then begin
        Result := False;
        Log('Could not restore owned binaries: ' + ManagedEntry(Index));
      end else Moved[Index] := False;
    end;
  end;
  if Result then begin
    RemoveDir(BackupPath + '\docs');
    RemoveDir(BackupPath + '\config');
    Result := RemoveDir(BackupPath);
    BinaryBackupCreated := not Result;
    BinaryBackupComplete := False;
  end;
end;

function RunLifecycle(Action: String): Boolean;
var
  ScriptPath, PythonPath, RootPath, Params: String;
  ExitCode: Integer;
begin
  Result := False;
  RootPath := ExpandConstant('{app}');
  PythonPath := RootPath + '\runtime\python.exe';
  if not FileExists(PythonPath) then begin
    Log('GORGONA lifecycle: installed Python runtime is missing');
    Exit;
  end;
  if Action = 'uninstall' then
    ScriptPath := RootPath + '\src\gorgona\service\lifecycle.py'
  else begin
    ExtractTemporaryFile('gorgona-install-lifecycle.py');
    ScriptPath := ExpandConstant('{tmp}\gorgona-install-lifecycle.py');
  end;
  if not FileExists(ScriptPath) then Exit;
  Params := '"' + ScriptPath + '" ' + Action + ' "' + RootPath + '"';
  if not Exec(PythonPath, Params, RootPath, SW_HIDE, ewWaitUntilTerminated, ExitCode) then begin
    Log('GORGONA lifecycle process could not start');
    Exit;
  end;
  Result := ExitCode = 0;
  if not Result then Log('GORGONA lifecycle ' + Action + ' returned ' + IntToStr(ExitCode));
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
#if Int(RcTestMode) || Int(LifecycleTestMode)
  if CompareText(ExpandConstant('{app}'), ExpandConstant('{localappdata}\Programs\' +
#if Int(RcTestMode)
      'GORGONA-RC-Test'
#else
      'GORGONA-Release-Validation'
#endif
      )) <> 0 then begin
    Result := 'Validation builds require their own installation directory.';
    Exit;
  end;
#endif
  if QuiescedBySetup then begin
    ShowUpdate;
    try
      ReportStage('Rechecking the recovery copy');
      if not BinaryBackupComplete or not BackupIntact then
        Result := 'Preservation failed. Cancel setup and recover the previous installation first.';
    finally
      HideUpdate;
    end;
    Exit;
  end;
  if DirExists(BackupPath) or FileExists(BackupPath) then begin
    Result := 'A previous update backup needs recovery. No files were changed.';
    Exit;
  end;
  if DirExists(ExpandConstant('{app}\.git')) or
     FileExists(ExpandConstant('{app}\.git')) then begin
    Result := 'Do not install into a source repository. Choose a separate application directory.';
    Exit;
  end;
  if FileExists(ExpandConstant('{app}\runtime\python.exe')) then begin
    ShowUpdate;
    try
      ReportStage('Pausing monitoring safely');
      if not RunLifecycle('prepare') then
        Result := 'The existing GORGONA monitor could not stop safely. Installation was cancelled.'
      else begin
        QuiescedBySetup := True;
        if not BackupBinaries then begin
          Result := 'The existing program files could not be preserved. Installation was cancelled.';
          if BinaryBackupCreated and not RestoreBinaries then begin
            Log('Partial backup retained for recovery.');
            Exit;
          end;
          RestartAttempted := True;
          if RunLifecycle('finish') then begin
            QuiescedBySetup := False;
            RestartAttempted := False;
          end;
        end;
      end;
    finally
      HideUpdate;
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and QuiescedBySetup then begin
    ShowUpdate;
    try
      ReportStage('Checking recovery files after installation');
      if not BackupIntact then
        RaiseException('Preserved files changed during setup. Recovery required.');
      ReportStage('Restoring the monitoring state');
      RestartAttempted := True;
      if not RunLifecycle('finish') then begin
        // Pause before Inno starts its own rollback and removes the new runtime.
        if RunLifecycle('pause') then RestartAttempted := False;
        RaiseException('GORGONA could not restart its own monitor after installation.');
      end;
      QuiescedBySetup := False;
      if BinaryBackupCreated then begin
        ReportStage('Cleaning up the verified recovery copy');
        if DelTree(BackupPath, True, True, True) then
          BinaryBackupCreated := False
        else
          Log('Update succeeded, but the previous binary backup could not be removed.');
      end;
    finally
      HideUpdate;
    end;
  end;
end;

// Inno can still finish with code 0 after an ssPostInstall exception.
// Never launch the new runtime when recovery is pending.
function CanLaunch: Boolean;
begin
  Result := not QuiescedBySetup;
end;

function GetCustomSetupExitCode: Integer;
begin
  Result := 0;
  if QuiescedBySetup then begin
    Log('GORGONA update failed. Recovery required; returning code 20.');
    Result := 20;
  end;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID = wpFinished) and QuiescedBySetup then begin
    WizardForm.FinishedHeadingLabel.Caption := 'GORGONA update failed';
    WizardForm.FinishedLabel.Caption :=
      'Close Setup to attempt recovery. Check the setup log before starting GORGONA.';
  end;
end;

procedure DeinitializeSetup;
begin
  if QuiescedBySetup and RestartAttempted and BinaryBackupCreated and
     not RunLifecycle('pause') then begin
    Log('Rollback blocked: monitor shutdown unconfirmed. Backup retained.');
    Exit;
  end;
  if QuiescedBySetup and BinaryBackupComplete and not BackupIntact then begin
    Log('Backup incomplete. Retaining all files for recovery without starting monitoring.');
    Exit;
  end;
  if QuiescedBySetup and BinaryBackupCreated and not RestoreBinaries then begin
    Log('Rollback could not restore all binaries. Backup retained; do not start monitoring.');
    Exit;
  end;
  if QuiescedBySetup and not RunLifecycle('finish') then
    Log('GORGONA lifecycle: restart failed; inspect the installed service before leaving it unattended');
end;

function InitializeUninstall: Boolean;
begin
  Result := RunLifecycle('uninstall');
  if not Result then
    Log('GORGONA lifecycle: uninstall blocked to preserve the running monitor');
end;
