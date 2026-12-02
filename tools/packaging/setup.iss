; Inno Setup 脚本：国轩图库管理系统安装包
; 编译：ISCC.exe tools/packaging/setup.iss
; 依赖：先运行 PyInstaller 生成 dist/GuoxuanDrawingLibrary/
;
; 设计要点：
; 1. 固定安装到当前用户文档目录，不显示目录选择页、不继承旧安装路径；
;    避免测试机把安装包 exe 误填为安装目录导致“Windows 无法访问指定路径”。
; 2. 安装向导末尾调用独立 EnvProbe，展示本机外部软件探测清单
; 3. CAD/Excel 缺失只提示、不阻断安装（商业软件无法随包分发）
; 4. 仅全新安装写入空库；现有安装缺少默认库时停止并提示核查
; 5. 当前卸载清单保留业务库与运行期日志

#define MyAppName "国轩图库管理系统"
#define MyAppVersion "0.1.23"
#define MyAppPublisher "国轩"
#define MyAppExeName "GuoxuanDrawingLibrary.exe"
#define ProbeExeName "env_probe_tool.exe"
#ifndef SourceDir
  #define SourceDir "..\..\dist\GuoxuanDrawingLibrary_v130"
#endif
#ifndef ProbeSourceDir
  #define ProbeSourceDir "..\..\dist\env_probe_tool_rel6"
#endif
; 安装包与卸载项的图标，与主程序 exe 用同一份品牌图标
#define BrandIcon "..\..\apps\desktop\assets\app.ico"

[Setup]
AppId={{A7E3C1D5-6F42-4B8E-9D31-5C0A7E2F4B90}
; 替换旧版同应用的卸载记录，避免继续沿用其中的业务库删除条目。
UninstallLogMode=overwrite
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
; 安装到用户文档目录：每用户独立、普通权限可写（图纸入库需写库），无需管理员
DefaultDirName={userdocs}\GuoxuanDrawingLibrary
; 不显示目录选择页；继承旧路径但由 InitializeWizard 清洗，只保留真实目录。
UsePreviousAppDir=yes
DisableDirPage=yes
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
LicenseFile=
OutputDir=..\..\installer
OutputBaseFilename=GuoxuanDrawingLibrary_Setup_v{#MyAppVersion}
SetupIconFile={#BrandIcon}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
; 覆盖升级前强制关闭正在运行的主程序与探测器，避免 dll/pyd/exe 被占用导致安装失败
CloseApplications=force
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no
; 主程序与探测器都是 x64 PE，纯 32 位系统装完也起不来，编译期就挡掉
ArchitecturesAllowed=x64compatible
UninstallDisplayIcon={app}\{#MyAppExeName}

[Languages]
; 使用项目内自带的简体中文语言包（Inno Setup 默认安装不含中文）
Name: "chinese"; MessagesFile: "ChineseSimplified.isl"

[Messages]
; 安装器启动阶段看不到 Pascal 代码，只能覆盖 Inno 自身文案，直接告诉现场怎么处理。
; 不要写 {sys} 这类花括号常量，Pascal/消息解析会把注释提前闭合。
LdrCannotExecTemp=无法在临时目录执行安装程序。通常是安装包被 Windows 锁定、临时目录权限异常或安全软件拦截。请先右键安装包“属性”勾选“解除锁定”，把 TEMP/TMP 指向当前用户下的 GDLSetupTemp 目录，或临时退出安全软件后重试。安装程序已中止。

[Tasks]
; 桌面快捷方式不再做成可选项：它是常用入口，做成任务后静默安装/升级时不会创建，
; 旧 .lnk 也永远不会被改写，图标就一直停在第一次安装的那版。
Name: "quicklaunchicon"; Description: "创建快速启动栏快捷方式"; GroupDescription: "快捷方式:"; Flags: unchecked

[InstallDelete]
; 覆盖升级（不卸载直接安装新版）时清理旧版程序代码与探测器副本，避免残留旧版模块；
; 绝不触碰 _internal\database、Config、sandbox、backups、audit、logs 等用户数据。
Type: filesandordirs; Name: "{app}\EnvProbe"
Type: filesandordirs; Name: "{app}\_internal\apps"
Type: filesandordirs; Name: "{app}\_internal\core"
Type: filesandordirs; Name: "{app}\_internal\modules"
Type: filesandordirs; Name: "{app}\_internal\skills"
Type: filesandordirs; Name: "{app}\_internal\__pycache__"

[Files]
Source: "{#SourceDir}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
; 正式库（_internal\database\guoxuan_library.db）必须从通配复制里排除：
; 它是业务数据，不是程序文件。以前用 ignoreversion 整体覆盖，等于每次升级都用空库冲掉图纸记录。
Source: "{#SourceDir}\_internal\*"; DestDir: "{app}\_internal"; Excludes: "\database\guoxuan_library.db,\database\guoxuan_library.db-*"; Flags: ignoreversion recursesubdirs createallsubdirs
; 空库模板只在目标不存在时落位（全新安装），已有工位的数据一律保留；卸载也不删。
Source: "{#SourceDir}\_internal\database\guoxuan_library.db"; DestDir: "{app}\_internal\database"; Flags: onlyifdoesntexist uninsneveruninstall
; 安装向导专用探测工具（console CLI，独立 _internal 子目录，绝不与主程序混放）
Source: "{#ProbeSourceDir}\{#ProbeExeName}"; DestDir: "{app}\EnvProbe"; Flags: ignoreversion
Source: "{#ProbeSourceDir}\_internal\*"; DestDir: "{app}\EnvProbe\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
; IconFilename 必须显式指定：Filename 里含 {app} 常量时 Inno 编译期无法从目标 exe 提取图标，
; 会退回安装包自带的内置图标（就是那个"文件夹+箭头"的通用图标）。指向 exe 后由系统在运行时取图标。
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"; IconFilename: "{app}\{#MyAppExeName}"
; 桌面快捷方式每次都重写（无条件），保证图标与当前 exe 一致；
; 否则升级时旧 .lnk 不被改写，用户看到的还是第一次安装那版的图标。
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"
Name: "{userappdata}\Microsoft\Internet Explorer\Quick Launch\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; Tasks: quicklaunchicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent
; 图标缓存刷新放在 [Code] 的 CurStepChanged 里做：
; 32 位安装器的 {sys} 指向 SysWOW64，而 ie4uinit.exe 只在 System32 存在，
; 写成 [Run] 会直接 CreateProcess 失败（错误码 2）中断整个安装。

[UninstallDelete]
; 卸载时清理程序产物、缓存与探测目录；若用户选择彻底卸载，会在 CurUninstallStepChanged 中一并移除残留目录。
Type: filesandordirs; Name: "{app}\EnvProbe"
Type: filesandordirs; Name: "{app}\_internal\apps"
Type: filesandordirs; Name: "{app}\_internal\core"
Type: filesandordirs; Name: "{app}\_internal\modules"
Type: filesandordirs; Name: "{app}\_internal\skills"
Type: filesandordirs; Name: "{app}\_internal\__pycache__"
Type: filesandordirs; Name: "{app}\_internal\sandbox\OCRCache"
Type: filesandordirs; Name: "{app}\_internal\sandbox\Temp"
Type: filesandordirs; Name: "{localappdata}\GuoxuanDrawingLibrary"
Type: dirifempty; Name: "{app}\_internal\sandbox"
Type: dirifempty; Name: "{app}\_internal\database"
Type: dirifempty; Name: "{app}\_internal\logs"
Type: dirifempty; Name: "{app}\_internal"
Type: dirifempty; Name: "{app}"

[Code]
var
  ProbePage: TWizardPage;
  ProbeMemo: TMemo;
  ProbeDetailsToggle: TNewCheckBox;
  ProbeSummary, ProbeDetails: String;
  ProbeDone: Boolean;

procedure ForceStopRunningApp;
var
  ResultCode: Integer;
begin
  // 若软件或环境探测器仍在运行，覆盖安装或卸载前先尝试温和结束再强停，释放 DLL 与 WAL 句柄。
  Exec('taskkill.exe', '/F /IM {#MyAppExeName} /T', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Exec('taskkill.exe', '/F /IM {#ProbeExeName} /T', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(400);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  DatabasePath, LegacyDbPath, SeparateDbPath: String;
begin
  Result := '';
  ForceStopRunningApp;

  DatabasePath := ExpandConstant('{app}\_internal\database\guoxuan_library.db');
  if FileExists(DatabasePath) then exit;

  // 若旧版把数据库放在 template_db（v0.1.11/v0.1.12 历史布局），覆盖升级时先无缝迁到新位置。
  LegacyDbPath := ExpandConstant('{app}\_internal\template_db\guoxuan_library.db');
  if FileExists(LegacyDbPath) then
  begin
    ForceDirectories(ExtractFileDir(DatabasePath));
    CopyFile(LegacyDbPath, DatabasePath, True);
    exit;
  end;

  // 若启用了独立数据目录（ProgramData），允许直接覆盖升级程序文件，不再误报默认库缺失阻断安装。
  SeparateDbPath := ExpandConstant('{commonappdata}\GuoxuanDrawingLibrary\database\guoxuan_library.db');
  if FileExists(SeparateDbPath) then exit;

  // 残存旧锁文件/缓存但无主库时仅作提示并允许用户选择继续，避免卡死覆盖重装。
  if (DirExists(DatabasePath + '.section-cache') or
      DirExists(DatabasePath + '.admission-journal') or FileExists(DatabasePath + '-wal') or
      FileExists(DatabasePath + '-shm') or FileExists(DatabasePath + '-journal')) then
  begin
    if not WizardSilent then
    begin
      if MsgBox('检测到旧版图库缓存或日志目录，但未找到默认数据库文件。' + #13#10 +
                '若您此前将图库配置在其他数据目录或希望重新初始化安装，可点击“是”继续安装。',
                mbConfirmation, MB_YESNO) <> IDYES then
      begin
        Result := '用户取消安装：请先核对历史图库路径与备份后重试。';
      end;
    end;
  end;
end;

function InitializeUninstall(): Boolean;
begin
  ForceStopRunningApp;
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  AppDir, ProgDataDir, LocalAppDir: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, 'Software\GuoxuanDrawingLibrary');
    RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, 'Software\国轩图库');
    RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, 'Software\Guoxuan');

    AppDir := ExpandConstant('{app}');
    ProgDataDir := ExpandConstant('{commonappdata}\GuoxuanDrawingLibrary');
    LocalAppDir := ExpandConstant('{localappdata}\GuoxuanDrawingLibrary');

    if UninstallSilent then
    begin
      RemoveDir(AppDir + '\_internal\logs');
      RemoveDir(AppDir + '\_internal\sandbox');
      RemoveDir(AppDir + '\_internal\database');
      RemoveDir(AppDir + '\_internal');
      RemoveDir(AppDir);
    end
    else
    begin
      if MsgBox('是否一并彻底清理软件运行期生成的本地数据库、配置、暂存区与日志目录？' + #13#10 +
                '（您在桌面或自定义目录中已正式入库的图纸与 Excel 总账不会被删除。）',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON1) = IDYES then
      begin
        DelTree(AppDir + '\_internal', True, True, True);
        DelTree(AppDir + '\EnvProbe', True, True, True);
        RemoveDir(AppDir);
        DelTree(LocalAppDir, True, True, True);
        DelTree(ProgDataDir, True, True, True);
      end
      else
      begin
        RemoveDir(AppDir + '\_internal\logs');
        RemoveDir(AppDir + '\_internal');
        RemoveDir(AppDir);
      end;
    end;
  end;
end;

procedure ToggleProbeDetails(Sender: TObject);
begin
  ProbeMemo.Text := ProbeSummary;
  if ProbeDetailsToggle.Checked then
    ProbeMemo.Text := ProbeSummary + #13#10 + #13#10 + ProbeDetails;
  ProbeMemo.SelStart := 0;
end;

procedure SanitizeInstallDir;
var
  Dir, DefaultDir: String;
begin
  DefaultDir := ExpandConstant('{userdocs}\GuoxuanDrawingLibrary');
  if not Assigned(WizardForm.DirEdit) then exit;

  Dir := Trim(WizardForm.DirEdit.Text);
  // 旧卸载记录把安装包 exe 当成安装目录时，必须丢弃，否则 Windows 无法访问该路径。
  if (Dir = '') or FileExists(Dir) or (CompareText(ExtractFileExt(Dir), '.exe') = 0) then
  begin
    WizardForm.DirEdit.Text := DefaultDir;
    exit;
  end;

  // 真实存在的历史安装目录继续保留，避免覆盖升级时丢库；不存在的异常路径回退默认目录。
  if (not DirExists(Dir)) and (CompareText(Dir, DefaultDir) <> 0) then
    WizardForm.DirEdit.Text := DefaultDir;
end;

procedure InitializeWizard;
begin
  SanitizeInstallDir;
  { 安装文件复制完成后展示环境探测页（此时 exe 已就位） }
  ProbePage := CreateCustomPage(wpInstalling, '外部环境自检', '正在扫描本机外部软件，请稍候...');
  ProbeDetailsToggle := TNewCheckBox.Create(ProbePage);
  ProbeDetailsToggle.Parent := ProbePage.Surface;
  ProbeDetailsToggle.Align := alBottom;
  ProbeDetailsToggle.Height := ScaleY(28);
  ProbeDetailsToggle.Caption := '显示检测路径与来源';
  ProbeDetailsToggle.Visible := False;
  ProbeDetailsToggle.OnClick := @ToggleProbeDetails;
  ProbeMemo := TMemo.Create(ProbePage);
  ProbeMemo.Parent := ProbePage.Surface;
  ProbeMemo.Align := alClient;
  ProbeMemo.ReadOnly := True;
  ProbeMemo.ScrollBars := ssVertical;
  ProbeMemo.WordWrap := True;
  ProbeMemo.Lines.Add('正在检测，请稍候...');
  ProbeDone := False;
end;

function IconCacheTool: String;
begin
  // ie4uinit.exe 只有 System32 一份；32 位安装器的 sys 常量会重定向到 SysWOW64，那里没有这个文件。
  // 注意：Pascal 注释用花括号时内部不能再出现花括号，否则注释会被提前闭合。
  Result := ExpandConstant('{win}\System32\ie4uinit.exe');
  if not FileExists(Result) then
    Result := ExpandConstant('{sys}\ie4uinit.exe');
end;

procedure RefreshIconCache;
var
  Tool: String;
  ResultCode: Integer;
begin
  Tool := IconCacheTool;
  if not FileExists(Tool) then exit;
  Exec(Tool, '-show', '', SW_HIDE, ewNoWait, ResultCode);
  Exec(Tool, '-ClearIconCache', '', SW_HIDE, ewNoWait, ResultCode);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  { 快捷方式在 [Icons] 里无条件重写，这里补一次图标缓存刷新。 }
  if CurStep = ssPostInstall then
    RefreshIconCache;
end;

procedure CurPageChanged(CurPageID: Integer);
var
  ProbeFile: string;
  ResultCode: Integer;
  Lines: TStringList;
  i: Integer;
  Succeeded, InDetails: Boolean;
begin
  { 注意：CurPageChanged 在安装前的页面即触发，此时不可展开安装目录常量。
    合规空库已随 _internal/database/ 打包，安装复制即就位，本回调只做环境探测展示。 }

  if (CurPageID = ProbePage.ID) and (not ProbeDone) then
  begin
    ProbeDone := True;
    Succeeded := False;
    InDetails := False;
    ProbeSummary := '';
    ProbeDetails := '';
    ProbeFile := ExpandConstant('{tmp}\gdl_env_probe.txt');
    { 调用独立探测工具：复用 Python 侧 env_probe，不重写判定逻辑 }
    if Exec(ExpandConstant('{app}\EnvProbe\{#ProbeExeName}'),
            '--out "' + ProbeFile + '"', '', SW_HIDE,
            ewWaitUntilTerminated, ResultCode) and (ResultCode = 0) and FileExists(ProbeFile) then
    begin
      Lines := TStringList.Create;
      try
        Lines.LoadFromFile(ProbeFile);
        if Lines.Count > 0 then
          Succeeded := Lines[0] = 'PROBE_OK';
        for i := 1 to Lines.Count - 1 do
        begin
          if Lines[i] = 'PROBE_DETAILS' then
            InDetails := True
          else if InDetails then
            ProbeDetails := ProbeDetails + Lines[i] + #13#10
          else
            ProbeSummary := ProbeSummary + Lines[i] + #13#10;
        end;
      finally
        Lines.Free;
      end;
      DeleteFile(ProbeFile);
    end;
    if Succeeded then
    begin
      ProbePage.Description := '检测完成 · 下方为本机功能所需组件的检查结果';
      ProbeDetailsToggle.Visible := ProbeDetails <> '';
    end
    else
    begin
      ProbePage.Description := '检测未完成';
      ProbeSummary := '环境探测未能完成，安装完成后可在设置页重新探测。';
    end;
    WizardForm.PageDescriptionLabel.Caption := ProbePage.Description;
    ToggleProbeDetails(ProbeDetailsToggle);
  end;
end;
