; Two installers from this script (installer/build.py): the full installer, and with Dependencies (their fingerprint)
; the update package, which holds the program alone and installs it only over the dependencies it was built for.
[Setup]
AppId=TALYX-Fork.Desktop
AppName=TALYX-Fork
AppVersion={#Version}
AppPublisher=TALYX-Fork (unofficial derivative of TalyxTerminal)
AppPublisherURL=https://github.com/910610915/TalyxTerminal
AppUpdatesURL=https://github.com/910610915/TalyxTerminal/releases
DisableDirPage=yes
UsePreviousAppDir=no
CloseApplications=no
RestartApplications=no
InfoBeforeFile={#Payload}\FORK.txt
; The desktop holds this mutex while it runs (host/desktop/app.py): Setup asks to quit TALYX-Fork before replacing its files.
AppMutex=TALYX-Fork.Desktop
DefaultDirName={localappdata}\Programs\TALYX-Fork
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableProgramGroupPage=yes
OutputDir={#Build}
#ifdef Dependencies
OutputBaseFilename=TALYX-Fork-Update-x64-{#Copy(Dependencies, 1, 16)}
#else
OutputBaseFilename=TALYX-Fork-Setup-x64
#endif
SetupIconFile={#Payload}\host\desktop\talyx.ico
UninstallDisplayIcon={app}\host\desktop\talyx.ico
Compression=lzma2/fast
LZMANumBlockThreads=4
SolidCompression=yes
WizardStyle=modern
SetupLogging=no

#ifndef Dependencies
[InstallDelete]
; An upgrade replaces the program, not adds to it: a file the new version no longer has (a removed module, an old
; package's files in the environment) would otherwise stay and still be loaded. The user's data and files are not here
; (they are under %LOCALAPPDATA%\TALYX-Fork\Data), so these folders are the program alone.
Type: filesandordirs; Name: "{app}\host"
Type: filesandordirs; Name: "{app}\kernel"
Type: filesandordirs; Name: "{app}\modules"
Type: filesandordirs; Name: "{app}\sdk"
Type: filesandordirs; Name: "{app}\vocabulary"
Type: filesandordirs; Name: "{app}\contracts"
Type: filesandordirs; Name: "{app}\scripts"
Type: filesandordirs; Name: "{app}\web"
Type: filesandordirs; Name: "{app}\examples"
Type: filesandordirs; Name: "{app}\docs"
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\.venv"
#endif

[Files]
Source: "{#Payload}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion; Excludes: "__pycache__,*.pyc"
#ifndef Dependencies
Source: "{#Build}\MicrosoftEdgeWebview2Setup.exe"; Flags: dontcopy
#endif

[Icons]
Name: "{userprograms}\TALYX-Fork"; Filename: "{app}\.venv\Scripts\pythonw.exe"; Parameters: "-B -X utf8 ""{app}\launch.py"""; WorkingDir: "{app}"; IconFilename: "{app}\host\desktop\talyx.ico"; AppUserModelID: "TALYX-Fork.Desktop"
Name: "{userdesktop}\TALYX-Fork"; Filename: "{app}\.venv\Scripts\pythonw.exe"; Parameters: "-B -X utf8 ""{app}\launch.py"""; WorkingDir: "{app}"; IconFilename: "{app}\host\desktop\talyx.ico"; AppUserModelID: "TALYX-Fork.Desktop"

[Run]
Filename: "{app}\.venv\Scripts\pythonw.exe"; Parameters: "-B -X utf8 ""{app}\launch.py"""; Description: "Open TALYX-Fork"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\.venv\Scripts\python.exe"; Parameters: "-B -X utf8 ""{app}\launch.py"" --uninstall"; Flags: runhidden waituntilterminated

[Code]
function ForkAttributes(Name: String): LongWord;
  external 'GetFileAttributesW@kernel32.dll stdcall';
// Never clear another installation's directories, even when /DIR is supplied silently.
function CheckForkTarget(): String;
var
  Target: String;
  Find: TFindRec;
begin
  Result := 'Choose the dedicated TALYX-Fork folder. Existing unrelated files cannot be replaced.';
  Target := ExpandFileName(ExpandConstant('{app}'));
  if CompareText(Target, ExpandFileName(ExpandConstant('{localappdata}\Programs\TALYX-Fork'))) <> 0 then Exit;
  if DirExists(Target) and ((ForkAttributes(Target) and $400) <> 0) then Exit;
  if DirExists(Target) and not FileExists(Target + '\FORK.txt') then begin
    if FindFirst(Target + '\*', Find) then begin
      try
        repeat
          if (Find.Name <> '.') and (Find.Name <> '..') then Exit;
        until not FindNext(Find);
      finally
        FindClose(Find);
      end;
    end;
  end;
  Result := '';
end;

#ifdef Dependencies
const
  // The program's folders, the dependencies inside them (left as they are) and the project's own entries in the
  // environment (replaced with the rest of the program); build.py names the last two.
  ProgramFolders = 'host;kernel;modules;sdk;vocabulary;contracts;scripts;web;examples;docs';
  Kept = '{#Kept}';
  Project = '{#Project}';

function NextItem(var Rest: String): String;
var
  Split: Integer;
begin
  Split := Pos(';', Rest + ';');
  Result := Copy(Rest, 1, Split - 1);
  Delete(Rest, 1, Split);
end;

// Whether the folder Relative (to {app}) is a dependency, or with Inside whether one lies within it.
function IsKept(const Relative: String; Inside: Boolean): Boolean;
var
  Rest, Item: String;
begin
  Result := False;
  Rest := Kept;
  while Rest <> '' do
  begin
    Item := NextItem(Rest);
    if Inside then
      Result := Result or (Pos(Lowercase(Relative) + '\', Lowercase(Item)) = 1)
    else
      Result := Result or (CompareText(Relative, Item) = 0);
  end;
end;

// Delete the program's folder Relative but the dependencies inside it.
procedure Clear(const Relative: String);
var
  Find: TFindRec;
  Path: String;
begin
  Path := ExpandConstant('{app}\') + Relative;
  if IsKept(Relative, False) then
    Exit;
  if not IsKept(Relative, True) then
  begin
    DelTree(Path, True, True, True);
    Exit;
  end;
  if FindFirst(Path + '\*', Find) then
    try
      repeat
        if (Find.Name <> '.') and (Find.Name <> '..') then
          if Find.Attributes and FILE_ATTRIBUTE_DIRECTORY <> 0 then
            Clear(Relative + '\' + Find.Name)
          else
            DeleteFile(Path + '\' + Find.Name);
      until not FindNext(Find);
    finally
      FindClose(Find);
    end;
end;

procedure DeleteMatching(const Pattern: String);
var
  Find: TFindRec;
  Folder: String;
begin
  Folder := ExtractFileDir(Pattern);
  if FindFirst(Pattern, Find) then
    try
      repeat
        if Find.Attributes and FILE_ATTRIBUTE_DIRECTORY <> 0 then
          DelTree(Folder + '\' + Find.Name, True, True, True)
        else
          DeleteFile(Folder + '\' + Find.Name);
      until not FindNext(Find);
    finally
      FindClose(Find);
    end;
end;

// Only over the dependencies this package was built for (the full installer wrote their fingerprint): before anything
// changes. Setup then ends with code 7, which TALYX-Fork follows with the full installer (host/updates.py).
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Installed: AnsiString;
begin
  Result := CheckForkTarget();
  if Result <> '' then Exit;
  if not FileExists(ExpandConstant('{app}\FORK.txt')) then begin
    Result := 'Install TALYX-Fork before applying this update.';
    Exit;
  end;
  if not LoadStringFromFile(ExpandConstant('{app}\dependencies.json'), Installed) or
      (Pos('"fingerprint": "{#Dependencies}"', String(Installed)) = 0) then
    Result := 'This update package only updates a TALYX-Fork installed with the same components. Run the full installer (TALYX-Fork-Setup-x64.exe) instead.';
end;

// An update replaces the program, not adds to it (see the full installer's [InstallDelete]), and leaves the
// dependencies and the user's data as they are.
procedure CurStepChanged(Step: TSetupStep);
var
  Rest: String;
begin
  if Step = ssInstall then
  begin
    Rest := ProgramFolders;
    while Rest <> '' do
      Clear(NextItem(Rest));
    Rest := Project;
    while Rest <> '' do
      DeleteMatching(ExpandConstant('{app}\') + NextItem(Rest));
  end;
end;
#else
const
  WebViewKey = 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';

function HasWebView(Root: Integer): Boolean;
var
  Version: String;
begin
  Result := RegQueryStringValue(Root, WebViewKey, 'pv', Version) and
    (Version <> '') and (Version <> '0.0.0.0');
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  Result := CheckForkTarget();
  if Result <> '' then Exit;
  if HasWebView(HKLM32) or HasWebView(HKCU) then Exit;
  ExtractTemporaryFile('MicrosoftEdgeWebview2Setup.exe');
  if not Exec(ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe'), '/silent /install',
      '', SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) or
      not (HasWebView(HKLM32) or HasWebView(HKCU)) then
    Result := Format('Microsoft WebView2 installation failed (%d). Check the internet connection and try again.', [Code]);
end;

procedure CurStepChanged(Step: TSetupStep);
begin
  if Step = ssPostInstall then
    if not SaveStringToFile(ExpandConstant('{app}\.venv\pyvenv.cfg'),
      Utf8Encode('home = ' + ExpandConstant('{app}\python') + #13#10 +
        'include-system-site-packages = false' + #13#10 + 'relocatable = true' + #13#10), False) then
      RaiseException('Could not configure the installed Python runtime.');
end;
#endif
