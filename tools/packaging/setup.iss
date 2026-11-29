; Inno Setup 脚本：国轩图库管理系统安装包
; 编译：ISCC.exe tools/packaging/setup.iss
; 依赖：先运行 PyInstaller 生成 dist/GuoxuanDrawingLibrary/
;
; 设计要点：
; 1. 安装目录默认 Program Files\GuoxuanDrawingLibrary（onedir 程序目录）
; 2. 安装向导末尾调用主程序 --env-probe-out，展示本机外部软件探测清单
; 3. CAD/Excel 缺失只提示、不阻断安装（商业软件无法随包分发）
; 4. 配置与用户数据由程序在 ProgramData\GuoxuanDrawingLibrary 自建
; 5. 卸载只删程序与快捷方式，保留 ProgramData 用户数据

#define MyAppName "国轩图库管理系统"
#define MyAppVersion "0.1.1"
#define MyAppPublisher "国轩"
#define MyAppExeName "GuoxuanDrawingLibrary.exe"
#define ProbeExeName "env_probe_tool.exe"
#define SourceDir "..\..\dist\GuoxuanDrawingLibrary_v111"
#define ProbeSourceDir "..\..\dist\env_probe_tool_rel"

[Setup]
AppId={{A7E3C1D5-6F42-4B8E-9D31-5C0A7E2F4B90}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\GuoxuanDrawingLibrary
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
LicenseFile=
OutputDir=..\..\installer
OutputBaseFilename=GuoxuanDrawingLibrary_Setup_v{#MyAppVersion}
SetupIconFile=
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64
UninstallDisplayIcon={app}\{#MyAppExeName}

[Languages]
; 使用项目内自带的简体中文语言包（Inno Setup 默认安装不含中文）
Name: "chinese"; MessagesFile: "ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式:"; Flags: unchecked
Name: "quicklaunchicon"; Description: "创建快速启动栏快捷方式"; GroupDescription: "快捷方式:"; Flags: unchecked

[Files]
Source: "{#SourceDir}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
; 空库模板单独成条：其复制完成的瞬间调用 EnsureFormalDb（此时 {app} 已初始化、模板已就位）
Source: "{#SourceDir}\_internal\template_db\guoxuan_library.db"; DestDir: "{app}\_internal\template_db"; Flags: ignoreversion; AfterInstall: EnsureFormalDb
; 安装向导专用探测工具（console CLI，独立 _internal 子目录，绝不与主程序混放）
Source: "{#ProbeSourceDir}\{#ProbeExeName}"; DestDir: "{app}\EnvProbe"; Flags: ignoreversion
Source: "{#ProbeSourceDir}\_internal\*"; DestDir: "{app}\EnvProbe\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon
Name: "{userappdata}\Microsoft\Internet Explorer\Quick Launch\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: quicklaunchicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 删除程序自身目录（Inno Setup 默认只删 [Files] 清单内的文件，空目录需显式清理）
; ProgramData 用户数据刻意保留
Type: filesandordirs; Name: "{app}\_internal\logs"
Type: filesandordirs; Name: "{app}\EnvProbe"

[Code]
var
  ProbePage: TWizardPage;
  ProbeMemo: TMemo;
  ProbeDone: Boolean;

procedure InitializeWizard;
begin
  { 安装文件复制完成后展示环境探测页（此时 exe 已就位） }
  ProbePage := CreateCustomPage(wpInstalling, '外部环境自检', '正在扫描本机外部软件，请稍候...');
  ProbeMemo := TMemo.Create(ProbePage);
  ProbeMemo.Parent := ProbePage.Surface;
  ProbeMemo.Align := alClient;
  ProbeMemo.ReadOnly := True;
  ProbeMemo.ScrollBars := ssBoth;
  ProbeMemo.WordWrap := False;
  ProbeMemo.Lines.Add('正在检测，请稍候...');
  ProbeDone := False;
end;

procedure EnsureFormalDb;
var
  TargetDb: string;
  TargetDir: string;
  TemplateDb: string;
begin
  TargetDb := ExpandConstant('{commonappdata}\GuoxuanDrawingLibrary\database\guoxuan_library.db');
  if FileExists(TargetDb) then
    Exit;
  TargetDir := ExpandConstant('{commonappdata}\GuoxuanDrawingLibrary\database');
  TemplateDb := ExpandConstant('{app}\_internal\template_db\guoxuan_library.db');
  if not ForceDirectories(TargetDir) then
    Exit;
  if FileExists(TemplateDb) then
    FileCopy(TemplateDb, TargetDb, False);
end;

procedure CurPageChanged(CurPageID: Integer);
var
  ProbeFile: string;
  ResultCode: Integer;
  Lines: TStringList;
  i: Integer;
begin
  { 注意：不可在此调用 EnsureFormalDb —— CurPageChanged 在安装前的页面即触发，
    此时安装目录常量尚未初始化，展开它会抛运行时错误。
    空库部署只由 [Files] 的 AfterInstall: EnsureFormalDb 完成（复制阶段目录已就绪）。 }

  if (CurPageID = ProbePage.ID) and (not ProbeDone) then
  begin
    ProbeDone := True;
    ProbeFile := ExpandConstant('{tmp}\gdl_env_probe.txt');
    { 调用独立探测工具：复用 Python 侧 env_probe，不重写判定逻辑 }
    if Exec(ExpandConstant('{app}\EnvProbe\{#ProbeExeName}'),
            '--out "' + ProbeFile + '"', '', SW_HIDE,
            ewWaitUntilTerminated, ResultCode) and FileExists(ProbeFile) then
    begin
      Lines := TStringList.Create;
      try
        Lines.LoadFromFile(ProbeFile);
        ProbeMemo.Lines.Clear;
        for i := 0 to Lines.Count - 1 do
        begin
          if Lines[i] = 'PROBE_OK' then continue;
          if Lines[i] = 'PROBE_FAIL' then
            ProbeMemo.Lines.Add('环境探测未能完成，安装完成后可在设置页重新探测。')
          else
            ProbeMemo.Lines.Add(Lines[i]);
        end;
      finally
        Lines.Free;
      end;
      DeleteFile(ProbeFile);
    end
    else
      ProbeMemo.Lines.Text := '环境探测未能完成，安装完成后可在设置页重新探测。';
  end;
end;
