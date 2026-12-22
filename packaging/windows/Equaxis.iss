#ifndef AppIdValue
  #define AppIdValue "{E7AA571C-D8B7-4C66-89D5-F745FDFFE14D}"
#endif
#ifndef ProgId
  #define ProgId "Equaxis.Worksheet"
#endif
#ifndef AppModelId
  #define AppModelId "Equaxis.Equaxis"
#endif
#ifndef RegistrationName
  #define RegistrationName "Equaxis"
#endif
#ifndef FileExtension
  #define FileExtension ".eqx"
#endif
#ifndef EquaxisLicense
  #define EquaxisLicense "..\..\LICENSE"
#endif

[Setup]
AppId={{#AppIdValue}
AppName={#RegistrationName}
AppVersion={#AppVersion}
VersionInfoVersion={#NumericVersion}
VersionInfoTextVersion={#AppVersion}
AppPublisher=Equaxis
AppMutex={#AppModelId}.WindowsApp
SetupMutex={#AppModelId}.Setup
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\Equaxis
DisableDirPage=no
DisableProgramGroupPage=yes
UsePreviousAppDir=yes
UsePreviousTasks=yes
DirExistsWarning=no
CloseApplications=no
ExtraDiskSpaceRequired={#ExtraBytes}
UninstallDisplaySize={#InstalledBytes}
SetupIconFile=..\..\src\equaxis\resources\Equaxis.ico
UninstallDisplayIcon={app}\Equaxis.exe,0
ChangesAssociations=yes
OutputBaseFilename=Equaxis-{#AppVersion}-windows-x64-Setup
WizardStyle=modern
InfoBeforeFile={#EquaxisLicense}

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "Создать ярлык на рабочем столе"; Flags: unchecked

[Files]
Source: "Space.ps1"; Flags: dontcopy
Source: "{#Payload}"; Flags: dontcopy nocompression

[Icons]
Name: "{userprograms}\{#RegistrationName}"; Filename: "{app}\Equaxis.exe"; WorkingDir: "{app}"; IconFilename: "{app}\Equaxis.exe"; AppUserModelID: "{#AppModelId}"; Check: not FileExists(ExpandConstant('{userprograms}\{#RegistrationName}.lnk'))
Name: "{userdesktop}\{#RegistrationName}"; Filename: "{app}\Equaxis.exe"; WorkingDir: "{app}"; IconFilename: "{app}\Equaxis.exe"; AppUserModelID: "{#AppModelId}"; Tasks: desktopicon; Check: not FileExists(ExpandConstant('{userdesktop}\{#RegistrationName}.lnk'))

[Registry]
Root: HKCU; Subkey: "Software\Classes\{#ProgId}"; ValueType: string; ValueData: "Расчётный документ Equaxis"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\{#ProgId}\DefaultIcon"; ValueType: string; ValueData: """{app}\Equaxis.exe"",0"
Root: HKCU; Subkey: "Software\Classes\{#ProgId}\shell\open\command"; ValueType: string; ValueData: """{app}\Equaxis.exe"" ""%1"""
Root: HKCU; Subkey: "Software\Classes\{#FileExtension}\OpenWithProgids"; ValueType: string; ValueName: "{#ProgId}"; ValueData: ""; Flags: uninsdeletevalue
Root: HKCU; Subkey: "Software\Classes\{#FileExtension}"; ValueType: string; ValueData: "{#ProgId}"; Check: CanSetDefaultEqx
Root: HKCU; Subkey: "Software\{#RegistrationName}\Capabilities"; ValueType: string; ValueName: "ApplicationName"; ValueData: "Equaxis"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\{#RegistrationName}\Capabilities"; ValueType: string; ValueName: "ApplicationDescription"; ValueData: "Инженерные расчёты и графики"
Root: HKCU; Subkey: "Software\{#RegistrationName}\Capabilities\FileAssociations"; ValueType: string; ValueName: "{#FileExtension}"; ValueData: "{#ProgId}"
Root: HKCU; Subkey: "Software\RegisteredApplications"; ValueType: string; ValueName: "{#RegistrationName}"; ValueData: "Software\{#RegistrationName}\Capabilities"; Flags: uninsdeletevalue

[Run]
Filename: "{app}\Equaxis.exe"; Description: "Запустить Equaxis"; WorkingDir: "{app}"; Flags: postinstall nowait skipifsilent unchecked; Check: RunAfterSetup

[Code]
const
  EqxKey = 'Software\Classes\{#FileExtension}';
  EqxChoice = 'Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\{#FileExtension}\UserChoice';
  UninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#AppIdValue}_is1';
  Inventory = 'installed-files.txt';
  BackupName = '.equaxis-update';
  AppMutexName = '{#AppModelId}.WindowsApp';
  StageCount = 7;

var
  PreviousPath, PreviousVersion, DeployedPath: String;
  AllowDowngrade, SetupSucceeded, CommitFailed, AutomaticUpdate: Boolean;
  DeploymentProgress: TOutputProgressWizardPage;
  RegistrationProgress: TNewProgressBar;
  RegistrationStageLabel: TNewStaticText;

function StageNumberText(Number: Integer): String;
begin
  Result := Format('Этап %d из %d', [Number, StageCount]);
end;

procedure InitializeWizard();
begin
  if not WizardSilent then
  begin
    DeploymentProgress := CreateOutputProgressPage('Установка Equaxis', 'Подготовка локальных компонентов');
    RegistrationProgress := TNewProgressBar.Create(WizardForm);
    RegistrationProgress.Parent := WizardForm.InstallingPage;
    RegistrationProgress.SetBounds(WizardForm.ProgressGauge.Left, WizardForm.ProgressGauge.Top,
      WizardForm.ProgressGauge.Width, WizardForm.ProgressGauge.Height);
    RegistrationProgress.Anchors := WizardForm.ProgressGauge.Anchors;
    RegistrationProgress.Max := StageCount;
    RegistrationStageLabel := TNewStaticText.Create(WizardForm);
    RegistrationStageLabel.Parent := WizardForm.InstallingPage;
    RegistrationStageLabel.Left := RegistrationProgress.Left;
    RegistrationStageLabel.Top := RegistrationProgress.Top + RegistrationProgress.Height + ScaleY(8);
    RegistrationStageLabel.Caption := StageNumberText(StageCount);
    WizardForm.ProgressGauge.Visible := False;
    WizardForm.FilenameLabel.Visible := False;
  end;
end;

procedure DeploymentStage(const Stage: String);
var
  Caption: String;
  Number: Integer;
begin
  if Stage = 'unpack' then begin Number := 1; Caption := 'Распаковка компонентов…'; end
  else if Stage = 'python' then begin Number := 2; Caption := 'Подготовка Python…'; end
  else if Stage = 'venv' then begin Number := 3; Caption := 'Создание виртуального окружения…'; end
  else if Stage = 'dependencies' then begin Number := 4; Caption := 'Установка зависимостей…'; end
  else if Stage = 'application' then begin Number := 5; Caption := 'Установка Equaxis…'; end
  else if Stage = 'verify' then begin Number := 6; Caption := 'Проверка окружения…'; end
  else Exit;
  Log('EQAXIS_PROGRESS ' + Stage);
  if DeploymentProgress <> nil then
  begin
    DeploymentProgress.SetText(Caption, StageNumberText(Number));
    DeploymentProgress.SetProgress(Number - 1, StageCount);
  end;
end;

procedure DeploymentOutput(const Line: String; const Error, FirstLine: Boolean);
begin
  if not Error and (Pos('EQAXIS_PROGRESS ', Line) = 1) then
    DeploymentStage(Copy(Line, Length('EQAXIS_PROGRESS ') + 1, MaxInt))
  else
    Log(Line);
end;

function GetFileAttributes(FileName: String): Cardinal;
  external 'GetFileAttributesW@kernel32.dll stdcall';

function VersionOrder(const Version: String): Int64;
var
  Major, Minor, Patch, Alpha, Separator: Integer;
  Tail: String;
begin
  Result := -1;
  Separator := Pos('.', Version);
  if Separator = 0 then
    Exit;
  Major := StrToIntDef(Copy(Version, 1, Separator - 1), -1);
  Tail := Copy(Version, Separator + 1, MaxInt);
  Separator := Pos('.', Tail);
  if Separator = 0 then
    Exit;
  Minor := StrToIntDef(Copy(Tail, 1, Separator - 1), -1);
  Tail := Copy(Tail, Separator + 1, MaxInt);
  Separator := Pos('a', Tail);
  Alpha := 65535;
  if Separator > 0 then
  begin
    Alpha := StrToIntDef(Copy(Tail, Separator + 1, MaxInt), -1);
    if Alpha >= 65535 then
      Exit;
    Tail := Copy(Tail, 1, Separator - 1);
  end;
  Patch := StrToIntDef(Tail, -1);
  if (Major < 0) or (Major > 32767) or (Minor < 0) or (Minor > 65535) or
     (Patch < 0) or (Patch > 65535) or (Alpha < 0) then
    Exit;
  Result := Major;
  Result := ((Result * 65536 + Minor) * 65536 + Patch) * 65536 + Alpha;
end;

function HasSwitch(const Switch: String): Boolean;
var
  I: Integer;
begin
  Result := True;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), Switch) = 0 then
      Exit;
  Result := False;
end;

function CreateUpdateMutex(Attributes: LongWord; Owner: Boolean; Name: String): LongWord;
  external 'CreateMutexW@kernel32.dll stdcall';

function RunAfterSetup(): Boolean;
begin
  Result := not AutomaticUpdate;
end;

function InitializeSetup(): Boolean;
var
  Gate: String;
  I: Integer;
begin
  Result := True;
  AutomaticUpdate := HasSwitch('/EQXUPDATE');
  if not RegKeyExists(HKCU, UninstallKey) then
  begin
    Result := not AutomaticUpdate;
    Exit;
  end;
  if not RegQueryStringValue(HKCU, UninstallKey, 'InstallLocation', PreviousPath) or
     not RegQueryStringValue(HKCU, UninstallKey, 'DisplayVersion', PreviousVersion) or
     (PreviousPath = '') or (VersionOrder(PreviousVersion) < 0) then
  begin
    SuppressibleMsgBox('Не удалось определить каталог или версию зарегистрированной Equaxis.',
      mbError, MB_OK, IDOK);
    Result := False;
    Exit;
  end;
  PreviousPath := RemoveBackslashUnlessRoot(ExpandFileName(PreviousPath));
  if AutomaticUpdate then
  begin
    Result := False;
    if (ExpandConstant('{param:EQXPREVIOUS|}') <> PreviousVersion) or
       (VersionOrder('{#AppVersion}') <= VersionOrder(PreviousVersion)) then
    begin
      Log('EQAXIS_UPDATE_VERSION_CHANGED');
      Exit;
    end;
    Gate := ExpandConstant('{param:EQXGATE|}');
    if (Copy(Gate, 1, 22) <> 'Global\Equaxis.Update.') or (Length(Gate) <> 86) or
       not CheckForMutexes(Gate) then
      Exit;
    for I := 23 to Length(Gate) do
      if Pos(Gate[I], '0123456789abcdef') = 0 then
        Exit;
    Result := CreateUpdateMutex(0, False, Gate + '.Setup') <> 0;
    Exit;
  end;
  if VersionOrder(PreviousVersion) > VersionOrder('{#AppVersion}') then
  begin
    if WizardSilent then
    begin
      AllowDowngrade := HasSwitch('/ALLOWDOWNGRADE');
      if not AllowDowngrade then
        Log('A newer Equaxis is installed. Silent downgrade requires /ALLOWDOWNGRADE.');
    end
    else
      AllowDowngrade := MsgBox('Установлена более новая версия Equaxis ' + PreviousVersion + '.' + #13#10 +
        'Установить версию {#AppVersion}? Проверьте совместимость своих документов с предыдущей версией.',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES;
    Result := AllowDowngrade;
  end;
end;

function CanSetDefaultEqx(): Boolean;
var
  Previous: String;
begin
  // Windows owns UserChoice. Register Equaxis as an option for an occupied extension.
  Result := not RegKeyExists(HKCU, EqxChoice);
  if Result and RegQueryStringValue(HKCR, '.eqx', '', Previous) then
    Result := Previous = '';
end;

function ExtendedPath(const Path: String): String;
begin
  if Copy(Path, 1, 2) = '\\' then
    Result := '\\?\UNC\' + Copy(Path, 3, MaxInt)
  else
    Result := '\\?\' + Path;
end;

function PlainPath(const Root, Relative: String): Boolean;
var
  Path, Parent: String;
begin
  Result := False;
  if (Relative = '') or (Relative[1] = '\') or (Pos('/', Relative) > 0) or
     (Pos(':', Relative) > 0) or (Pos('\..\', '\' + Relative + '\') > 0) or
     (Pos('\.\', '\' + Relative + '\') > 0) then
    Exit;
  Path := Root + '\' + Relative;
  repeat
    // Keep uninstall within real installation directories, including after relocation by junction.
    if (GetFileAttributes(ExtendedPath(Path)) and $400) <> 0 then
      Exit;
    Parent := ExtractFileDir(Path);
    if (Parent = '') or (Parent = Path) then
      Break;
    Path := Parent;
  until False;
  Result := True;
end;

function ManagedPath(const Relative: String): Boolean;
var
  Name: String;
begin
  Name := Lowercase(Relative + '\');
  Result := (Name = 'equaxis.exe\') or
    (Pos('.venv\', Name) = 1) or (Pos('python\', Name) = 1) or
    (Pos('licenses\', Name) = 1) or (Pos('examples\', Name) = 1);
end;

procedure RemovePayload(const Root: String);
var
  Entries: TArrayOfString;
  Index: Integer;
  Entry, Relative, Path: String;
begin
  if not PlainPath(Root, Inventory) or not LoadStringsFromFile(Root + '\' + Inventory, Entries) then
    Exit;
  for Index := 0 to GetArrayLength(Entries) - 1 do
  begin
    Entry := Entries[Index];
    if Copy(Entry, 1, 2) = 'E|' then
      Relative := Copy(Entry, 68, MaxInt)
    else
      Relative := Copy(Entry, 3, MaxInt);
    if not ManagedPath(Relative) or not PlainPath(Root, Relative) then
      Continue;
    Path := ExtendedPath(Root + '\' + Relative);
    if Copy(Entry, 1, 2) = 'D|' then
      RemoveDir(Path)
    else if Copy(Entry, 1, 2) = 'F|' then
      DeleteFile(Path)
    else if (Copy(Entry, 1, 2) = 'E|') and
      (CompareText(GetSHA256OfFile(Path), Copy(Entry, 3, 64)) = 0) then
      DeleteFile(Path);
  end;
  DeleteFile(Root + '\' + Inventory);
  RemoveDir(Root);
end;

function HasEntries(const Directory: String): Boolean;
var
  Entry: TFindRec;
begin
  Result := False;
  if FindFirst(AddBackslash(Directory) + '*', Entry) then
  try
    repeat
      if (Entry.Name <> '.') and (Entry.Name <> '..') then
      begin
        Result := True;
        Exit;
      end;
    until not FindNext(Entry);
  finally
    FindClose(Entry);
  end;
end;

function DestinationError(const Target: String): String;
begin
  Result := '';
  if PreviousPath <> '' then
  begin
    if CompareText(Target, PreviousPath) <> 0 then
      Result := 'Для обновления выберите каталог зарегистрированной Equaxis.' + #13#10 + PreviousPath
    else if not FileExists(AddBackslash(Target) + Inventory) then
      Result := 'В зарегистрированном каталоге отсутствует инвентарь файлов Equaxis.';
  end
  else if FileExists(Target) or HasEntries(Target) then
    Result := 'Для чистой установки выберите новый или пустой каталог.';
  if DirExists(AddBackslash(Target) + BackupName) then
    Result := 'В каталоге сохранились данные предыдущего развёртывания. Журнал поможет определить состояние.' + #13#10 +
      AddBackslash(Target) + BackupName;
end;

function NextButtonClick(Page: Integer): Boolean;
var
  Problem: String;
begin
  Result := True;
  if Page = wpSelectDir then
  begin
    Problem := DestinationError(RemoveBackslashUnlessRoot(ExpandFileName(WizardDirValue)));
    if Problem <> '' then
    begin
      SuppressibleMsgBox(Problem, mbError, MB_OK, IDOK);
      Result := False;
    end;
  end;
end;

function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo, MemoTypeInfo,
  MemoComponentsInfo, MemoGroupInfo, MemoTasksInfo: String): String;
var
  Action: String;
begin
  Action := 'Чистая установка Equaxis {#AppVersion}.';
  if PreviousVersion = '{#AppVersion}' then
    Action := 'Переустановка Equaxis {#AppVersion}.'
  else if VersionOrder(PreviousVersion) > VersionOrder('{#AppVersion}') then
    Action := 'Понижение версии Equaxis с ' + PreviousVersion + ' до {#AppVersion}.'
  else if PreviousVersion <> '' then
    Action := 'Обновление Equaxis с ' + PreviousVersion + ' до {#AppVersion}.';
  Result := Action + NewLine + NewLine + MemoDirInfo;
  Result := Result + NewLine + NewLine + 'Место для программы — около ' +
    IntToStr({#InstalledBytes} div 1048576) + ' МиБ.' + NewLine + 'Место для временных файлов — около ' +
    IntToStr({#TemporaryBytes} div 1048576) + ' МиБ.' + NewLine +
    'Если используется один том, требования складываются.';
  if MemoTasksInfo <> '' then
    Result := Result + NewLine + NewLine + MemoTasksInfo;
end;

function DeploymentLog(): String;
begin
  Result := ExpandConstant('{localappdata}\{#RegistrationName}\logs\setup-deployment.log');
end;

function RunPowershell(const Script, Arguments: String): Boolean;
var
  Code: Integer;
begin
  Result := Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + Script + '" ' + Arguments,
    '', SW_HIDE, ewWaitUntilTerminated, Code) and (Code = 0);
end;

function Deployment(const Mode, Target: String): Boolean;
var
  Arguments: String;
  Code: Integer;
begin
  Arguments := '-Mode ' + Mode + ' -Destination "' + Target + '" -Workspace "' +
    ExpandConstant('{tmp}\deploy-work') + '" -LogFile "' + DeploymentLog() + '"';
  if Mode = 'Prepare' then
  begin
    if PreviousVersion <> '' then
      Arguments := Arguments + ' -PreviousVersion "' + PreviousVersion + '"';
    if AllowDowngrade then
      Arguments := Arguments + ' -AllowDowngrade';
    Arguments := Arguments + ' -SetupAppId "{#AppIdValue}" -SetupProgId "{#ProgId}"' +
      ' -SetupRegistration "{#RegistrationName}" -SetupExtension "{#FileExtension}"' +
      ' -StartMenuShortcut "' + ExpandConstant('{userprograms}\{#RegistrationName}.lnk') + '"' +
      ' -DesktopShortcut "' + ExpandConstant('{userdesktop}\{#RegistrationName}.lnk') + '"';
  end;
  if Mode = 'Prepare' then
    Result := ExecAndLogOutput(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
      '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' +
      ExpandConstant('{tmp}\payload\Deploy.ps1') + '" ' + Arguments,
      '', SW_HIDE, ewWaitUntilTerminated, Code, @DeploymentOutput) and (Code = 0)
  else
    Result := RunPowershell(ExpandConstant('{tmp}\payload\Deploy.ps1'), Arguments);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Target, Bundle, Arguments, RegisteredPath, RegisteredVersion: String;
  Code: Integer;
begin
  Target := RemoveBackslashUnlessRoot(ExpandFileName(ExpandConstant('{app}')));
  if AutomaticUpdate and
     (not RegQueryStringValue(HKCU, UninstallKey, 'InstallLocation', RegisteredPath) or
      not RegQueryStringValue(HKCU, UninstallKey, 'DisplayVersion', RegisteredVersion) or
      (CompareText(RemoveBackslashUnlessRoot(ExpandFileName(RegisteredPath)), PreviousPath) <> 0) or
      (RegisteredVersion <> PreviousVersion)) then
  begin
    Log('EQAXIS_UPDATE_VERSION_CHANGED');
    Result := 'Регистрация Equaxis изменилась. Выполните проверку обновлений заново.';
    Exit;
  end;
  Result := DestinationError(Target);
  if Result <> '' then
    Exit;
  if CheckForMutexes(AppMutexName) then
  begin
    Log('EQAXIS_UPDATE_APP_RUNNING');
    Result := 'Закройте Equaxis и повторите установку.';
    Exit;
  end;
  ExtractTemporaryFile('Space.ps1');
  Arguments := '-Destination "' + Target + '" -Temporary "' + ExpandConstant('{tmp}') + '"' +
    ' -InstalledBytes {#InstalledBytes} -TemporaryBytes {#TemporaryBytes} -LogFile "' + DeploymentLog() + '"';
  if not RunPowershell(ExpandConstant('{tmp}\Space.ps1'), Arguments) then
  begin
    Log('EQAXIS_UPDATE_SPACE');
    Result := 'Недостаточно места или не удалось проверить свободное место на целевом и временном томах.' + #13#10 +
      DeploymentLog();
    Exit;
  end;
  DeploymentStage('unpack');
  if DeploymentProgress <> nil then
    DeploymentProgress.Show;
  try
    Bundle := ExpandConstant('{tmp}\payload');
    Result := 'Не удалось распаковать автономный пакет Equaxis.';
    ExtractTemporaryFile('payload.zip');
    if not ForceDirectories(Bundle) or not Exec(ExpandConstant('{sys}\tar.exe'),
      '-xf "' + ExpandConstant('{tmp}\payload.zip') + '" -C "' + Bundle + '"',
      '', SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) then
    begin
      Log('EQAXIS_UPDATE_UNPACK_FAILED');
      Exit;
    end;

    Result := 'Не удалось развернуть Equaxis.' + #13#10 + DeploymentLog();
    if not Deployment('Prepare', Target) then
    begin
      if DirExists(AddBackslash(Target) + BackupName) then
      begin
        if Deployment('Rollback', Target) then
          Log('EQAXIS_UPDATE_ROLLED_BACK');
      end;
      Log('EQAXIS_UPDATE_PREPARE_FAILED');
      Exit;
    end;
    DeployedPath := Target;
    Result := '';
  finally
    if DeploymentProgress <> nil then
      DeploymentProgress.Hide;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
  begin
    Log('EQAXIS_PROGRESS registration');
    WizardForm.StatusLabel.Caption := 'Создание ярлыков и регистрация приложения…';
    if RegistrationProgress <> nil then
      RegistrationProgress.Position := StageCount - 1;
  end;
  if (CurStep = ssPostInstall) and (RegistrationProgress <> nil) then
    RegistrationProgress.Position := StageCount;
  if CurStep = ssDone then
  begin
    SetupSucceeded := True;
    CommitFailed := not Deployment('Commit', DeployedPath);
    if CommitFailed then
    begin
      Log('EQAXIS_UPDATE_COMMIT_FAILED');
      SuppressibleMsgBox('Не удалось убрать резервные файлы после установки.' + #13#10 + DeploymentLog(),
        mbError, MB_OK, IDOK);
    end;
  end;
end;

function GetCustomSetupExitCode(): Integer;
begin
  if CommitFailed then
    Result := 20
  else
    Result := 0;
end;

procedure DeinitializeSetup();
begin
  if (DeployedPath <> '') and not SetupSucceeded then
  begin
    if Deployment('Rollback', DeployedPath) then
      Log('EQAXIS_UPDATE_ROLLED_BACK')
    else
      SuppressibleMsgBox('Не удалось завершить восстановление предыдущей установки.' + #13#10 + DeploymentLog(),
        mbError, MB_OK, IDOK);
  end;
end;

function InitializeUninstall(): Boolean;
begin
  Result := not DirExists(ExpandConstant('{app}\' + BackupName));
  if not Result then
    SuppressibleMsgBox('Сначала восстановите незавершённое развёртывание Equaxis.' + #13#10 + DeploymentLog(),
      mbError, MB_OK, IDOK);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Current: String;
begin
  if CurUninstallStep = usUninstall then
  begin
    if RegQueryStringValue(HKCU, EqxKey, '', Current) and (Current = '{#ProgId}') then
      RegDeleteValue(HKCU, EqxKey, '');
    RemovePayload(ExpandConstant('{app}'));
  end
  else if CurUninstallStep = usDone then
    RemoveDir(ExtendedPath(ExpandConstant('{app}')));
end;
